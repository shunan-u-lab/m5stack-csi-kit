"""グループの記録 1 回（sid）につき 1 つのメタデータ（``data/meta/<sid>.toml``。ADR 0011）.

- ``scan``: 記録のファイル 1 つから、自動で分かる項目を読む
- ``write_draft``: 初めての sid なら下書きを作り、もうあれば、そのファイルの分だけを足す
- ``set_layout``・``read_layout``: 記録と配置の結びつけ

人が書いた欄・コメントを消さないため、2 つ目からは文字の足し込みで直す。書き換えるのは、
自動で入れた値がそのまま残っている所（記録時間・最後の区間の終わり・分からなかった
ファームの版）だけ。
"""

from __future__ import annotations

import copy
import hashlib
import io as stdio
import re
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import IO, Any, cast

from csikit import io, meta
from csikit.layout import AUTO, NAME_PATTERN
from csikit.merge import session_of

SCHEMA_VERSION = 2
TX_RATE_HZ = 100  # csi-node の送る回数 [Hz]（ADR 0010 の 9。固定）
US_PER_SEC = 1_000_000
UNGROUPED = "0000"
_KV = re.compile(r"(\w+)=(\S+)")
_LAYOUT_LINE = re.compile(r'^layout = "[^"\n]*"', re.M)


@dataclass
class FileInfo:
    """記録のファイル 1 つから分かる項目."""

    sid: str
    node: int
    where: str  # sd・usb
    name: str  # 記録名（拡張子なし）
    gid: str = UNGROUPED
    start: datetime | None = None  # ファイルの始まりの日時
    duration_sec: float = 0.0
    rows: int = 0
    sha256: str = ""  # 展開した CSV の中身の SHA-256（圧縮しても変わらない）
    macs: dict[int, str] = field(default_factory=dict)  # 機番号 → MAC
    firmware_rev: str = meta.UNKNOWN
    channel: int | None = None
    mcs: int | None = None
    # (印の番号, ラベル, ファイルの始まりからの時刻 [sec])
    marks: list[tuple[str, str, float]] = field(default_factory=list)


def _open_binary(path: Path) -> IO[bytes]:
    """展開した中身を読む."""
    if path.name.endswith(io.RAW_ZST_SUFFIX):
        import zstandard

        # zstandard の読み手は行ごとに読めないので、間に挟む（閉じると元のファイルも閉じる）
        return stdio.BufferedReader(cast(stdio.RawIOBase, zstandard.open(path, "rb")))
    return path.open("rb")


def scan(path: Path) -> FileInfo:
    """記録のファイルを 1 回読んで、自動で分かる項目を集める（CSI は配列に読み込まない）.

    時刻は、開始の合図（無ければ最初の時刻のある行）から数える。

    Raises:
        OSError: 読めない。
        ValueError: グループの記録ではない。
    """
    key = session_of(path)
    if key is None:
        raise ValueError(f"グループの記録ではありません: {path}")
    info = FileInfo(*key, name=io.recording_name(path))
    digest, now, zero, stop = hashlib.sha256(), None, None, None
    cancelled: set[str] = set()
    marks: list[tuple[str, str, int]] = []
    with closing(_open_binary(path)) as f:
        for raw in f:
            digest.update(raw)
            if raw.startswith(b"CSI,"):
                info.rows += 1
                if info.mcs is None:
                    try:
                        info.mcs = io.parse_rx_line(raw.decode("ascii", "replace")).mcs
                    except ValueError:
                        pass  # 壊れた行。次の行で読む
                continue
            line = raw.decode("ascii", "replace").strip()
            kv = dict(_KV.findall(line))
            at = None
            if kv.get("rx_us", "").isdigit():  # 32 bit の一周を、前の行との差で直す
                us = int(kv["rx_us"])
                half = io.RX_TIMESTAMP_MODULUS // 2
                at = us if now is None else (
                    now + (us - now + half) % io.RX_TIMESTAMP_MODULUS - half)
                now = at
                zero = at if zero is None else zero
            if line.startswith("# capture start=") and info.start is None:
                info.start = datetime.fromisoformat(kv["start"]).astimezone()
            elif line.startswith("# mesh session") and kv.get("sid") == info.sid:
                info.gid = kv.get("gid", info.gid)
                info.firmware_rev = kv.get("fw", info.firmware_rev)
                info.macs[info.node] = io.colon_mac(kv["mac"])
            elif line.startswith("# tx id=") and (tx := io.parse_tx_header(line)) is not None:
                info.macs[int(kv["id"])] = tx[0]
            elif line.startswith("# mac=") and kv.get("channel", "").isdigit():
                info.channel = int(kv["channel"])
                info.firmware_rev = kv.get("fw", info.firmware_rev)
            elif line.startswith("# ticket ") and kv.get("sid") == info.sid and at is not None:
                if kv.get("kind") == "stop":
                    stop = at
                else:
                    zero = at
            elif line.startswith("# mark ev=") and at is not None:
                marks.append((kv["ev"], kv.get("label", meta.UNKNOWN), at))
            elif line.startswith("# cancel ev="):
                cancelled.add(kv.get("target", ""))
    info.sha256 = digest.hexdigest()
    if zero is not None and now is not None:
        end = now if stop is None else stop
        info.duration_sec = round(max(end - zero, 0) / US_PER_SEC, meta.TIME_DECIMALS)
        info.marks = [(ev, label, round(max(t - zero, 0) / US_PER_SEC, meta.TIME_DECIMALS))
                      for ev, label, t in marks if ev not in cancelled]
    info.macs = dict(sorted(info.macs.items()))
    return info


def _file_table(info: FileInfo) -> dict[str, Any]:
    """``[[files]]`` の 1 つ."""
    return {"node": info.node, "name": info.name, "source": info.where,
            "start": info.start.isoformat(timespec="milliseconds") if info.start else meta.UNKNOWN,
            "duration_sec": info.duration_sec, "rows": info.rows, "sha256": info.sha256}


def _event(info: FileInfo, mark: tuple[str, str, float], begin: datetime | None) -> dict[str, Any]:
    """``[[events]]`` の 1 つ（時刻は記録の始まりから）."""
    ev, label, t = mark
    if begin is not None and info.start is not None:
        t += (info.start - begin).total_seconds()
    return {"t_sec": round(max(t, 0.0), meta.TIME_DECIMALS), "ev": ev,
            "note": f"印（{label}）: TODO 何が起きたかを書く", "confirmed": False}


def _times(files: list[dict[str, Any]]) -> tuple[datetime | None, float]:
    """ファイルの一覧から、記録の始まりと長さ [sec] を出す."""
    known = [(datetime.fromisoformat(f["start"]), float(f["duration_sec"])) for f in files
             if f["start"] != meta.UNKNOWN]
    if not known:
        return None, max(float(f["duration_sec"]) for f in files)
    begin = min(s for s, _ in known)
    end = max(s + timedelta(seconds=d) for s, d in known)
    return begin, round((end - begin).total_seconds(), meta.TIME_DECIMALS)


def draft(info: FileInfo, label: str, experiment: str = meta.TODO,
          base: meta.Meta | None = None) -> meta.Meta:
    """1 つ目のファイルから下書きを作る（``base`` があれば、人・環境・基板の種類を写す）."""
    base = copy.deepcopy(base) if base else {}
    boards = {d.get("mac"): d.get("board", meta.TODO) for d in base.get("devices", [])}
    files = [_file_table(info)]
    begin, duration = _times(files)
    marks = [(name, t) for _, name, t in info.marks]
    events = [_event(info, m, begin) for m in info.marks if m[1] not in meta.ACTIVITY_MARKS]
    out: meta.Meta = {
        "schema": SCHEMA_VERSION, "recording": info.sid, "gid": info.gid,
        "experiment": experiment, "label": label, "purpose": meta.TODO, "layout": AUTO,
        "time": {"start": begin.isoformat(timespec="milliseconds") if begin else meta.UNKNOWN,
                 "duration_sec": duration if duration > 0 else meta.UNKNOWN},
        "devices": [{"name": f"N{n}", "mac": mac, "board": boards.get(mac, meta.TODO),
                     "firmware": meta.NODE_FIRMWARE,
                     "firmware_rev": info.firmware_rev if n == info.node else meta.UNKNOWN}
                    for n, mac in info.macs.items()],
        "radio": {"channel": meta.UNKNOWN if info.channel is None else info.channel,
                  "bandwidth": "HT20", "mcs": meta.UNKNOWN if info.mcs is None else info.mcs,
                  "tx_rate_hz": TX_RATE_HZ},
        "environment": base.get("environment") or {"people_in_room": meta.TODO,
                                                   "other_activity": meta.TODO},
        "subjects": base.get("subjects") or [{"id": meta.TODO, "role": meta.TODO}],
        "status": {"usable": meta.TODO, "issues": []},
    }
    if duration > 0:
        out["segments"] = meta.segments_from_marks(marks, duration, label)
    if events:
        out["events"] = events
    out["files"] = files
    return out


def _tables(name: str, items: list[dict[str, Any]]) -> str:
    """末尾に足す表の配列."""
    return "\n" + meta.dumps_meta({name: items}).strip() + "\n" if items else ""


def _append(text: str, info: FileInfo) -> str:
    """もうあるメタデータに、ファイル 1 つ分を足した文字を返す.

    Raises:
        ValueError: TOML として読めない・別の形。
    """
    old = meta.loads_meta(text)
    files = old.get("files")
    if old.get("schema") != SCHEMA_VERSION or not isinstance(files, list) or not files:
        raise ValueError("schema=2 のメタデータではありません")
    _, before = _times(files)
    begin, after = _times([*files, _file_table(info)])
    if after != before:  # 自動で入れた値が残っているときだけ直す
        shown = re.escape(meta.dumps_meta({"v": before}).strip().removeprefix("v = "))
        text = re.sub(rf"(^\[time\]\n(?:[^\[\n].*\n)*?duration_sec = )(?:{shown}|\"unknown\")$",
                      lambda m: f"{m.group(1)}{after}", text, count=1, flags=re.M)
        text = re.sub(rf"^end_sec = {shown}$", f"end_sec = {after}", text, flags=re.M)
    if info.firmware_rev != meta.UNKNOWN:
        text = re.sub(rf'(^name = "N{info.node}"\n(?:[^\[\n].*\n)*?firmware_rev = )"unknown"$',
                      lambda m: f'{m.group(1)}"{info.firmware_rev}"', text, count=1, flags=re.M)
    known = {e.get("ev") for e in old.get("events", [])}
    first = old.get("time", {}).get("start")
    origin = datetime.fromisoformat(first) if first not in (None, *meta.PLACEHOLDERS) else begin
    events = [_event(info, m, origin) for m in info.marks
              if m[0] not in known and m[1] not in meta.ACTIVITY_MARKS]
    text = text.rstrip("\n") + "\n" + _tables("events", events) + _tables("files",
                                                                         [_file_table(info)])
    meta.loads_meta(text)  # 足した後も読めることを確かめてから書く
    return text


def label_of(name: str, sid: str) -> str:
    """記録名（``<日時>-<ラベル>-<sid>-N01-S0001``）からラベルを取り出す."""
    parts = name.split(f"-{sid}-", 1)[0].split("-", 2)
    return parts[2] if len(parts) == 3 else name  # noqa: PLR2004


def meta_path(meta_dir: Path, sid: str) -> Path:
    """記録（sid）のメタデータの置き場."""
    return meta_dir / f"{sid}{meta.META_SUFFIX}"


def _write(path: Path, text: str) -> None:
    """書きかけを残さずに書く."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def write_draft(path: Path, meta_dir: Path, experiment: str = meta.TODO,
                base: meta.Meta | None = None) -> Path:
    """記録のファイル 1 つ分を ``<meta_dir>/<sid>.toml`` に入れる（無ければ下書きを作る）.

    Raises:
        FileExistsError: そのファイルはもう入っている。
        OSError: 読み書きできない。
        ValueError: グループの記録ではない・あるメタデータを読めない。
    """
    info = scan(path)
    out = meta_path(meta_dir, info.sid)
    if out.exists():
        text = out.read_text(encoding="utf-8")
        try:
            if any(f.get("name") == info.name for f in meta.loads_meta(text).get("files", [])):
                raise FileExistsError(f"もう入っています: {info.name}（{out}）")
            text = _append(text, info)
        except (KeyError, TypeError, ValueError) as e:
            raise ValueError(f"{out}: {info.name} を足せません: {e}") from e
    else:
        header = ["記録ツールが自動で書いた下書き（"
                  f"{datetime.now().isoformat(timespec='seconds')}）。TODO を埋める",
                  "書式: docs/decisions/0011-session-metadata-and-layouts.md。"
                  "layout = \"auto\" は、記録の始まりの時刻から配置を決める"]
        text = meta.dumps_meta(draft(info, label_of(info.name, info.sid), experiment, base), header)
    out.parent.mkdir(parents=True, exist_ok=True)
    _write(out, text)
    return out


def read_layout(meta_dir: Path, sid: str) -> str:
    """記録の配置の指定（メタデータが無い・指定が無ければ ``auto``）.

    Raises:
        ValueError: 読めない・形が違う。
    """
    path = meta_path(meta_dir, sid)
    if not path.exists():
        return AUTO
    value = meta.load_meta(path).get("layout", AUTO)
    if not isinstance(value, str) or not (value == AUTO or NAME_PATTERN.fullmatch(value)):
        raise ValueError(f"{path}: layout は \"auto\" か L01 の形で書いてください: {value!r}")
    return value


def set_layout(meta_dir: Path, sid: str, name: str) -> Path:
    """記録の配置を書き直す（ほかの行には触れない）.

    Raises:
        FileNotFoundError: メタデータが無い。
        ValueError: 書き直す行が無い。
    """
    path = meta_path(meta_dir, sid)
    text = path.read_text(encoding="utf-8")
    new, count = _LAYOUT_LINE.subn(f'layout = "{name}"', text, count=1)
    if count != 1:
        raise ValueError(f"{path}: layout の行がありません")
    _write(path, new)
    return path
