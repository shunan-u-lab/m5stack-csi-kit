"""機を置いた場所（``data/layouts/<配置番号>.toml``）の読み書き・検証・記録との結びつけ（ADR 0011）.

- 配置 1 つに 1 ファイル。機を 1 台でも動かしたら、新しい番号の配置を作る
- 記録には、同じグループの配置のうち、記録の始まりに有効だったものを当てる（``resolve``）。
  決められないときは推測しない（メタデータの ``layout`` に番号を書けば、それを使う）
- 座標は配置ごとに決めた原点からの長さ [m]。分からない値は ``"unknown"`` と書く

失敗時の挙動: 読めない・形の違うファイルが 1 つでもあれば LayoutError
（黙って飛ばすと、別の配置を当てうる）。
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from csikit import meta

SCHEMA_VERSION = 1
DEFAULT_DIR = Path("data") / "layouts"
AUTO = "auto"  # メタデータの layout: 記録の始まりの時刻から決める
NAME_PATTERN = re.compile(r"L\d{2,4}")
GID_PATTERN = re.compile(r"[0-9a-f]{4}")
NODE_RANGE = (1, 16)  # 機番号
MAX_COORDINATE_M = 1000.0  # 書き間違い（cm で書いた等）を見つけるための上限 [m]
COORDINATES = ("x_m", "y_m", "z_m")
SKIP = "-"  # 尋ねたときの「分からない」
HEADER = ["機を置いた場所（書式: docs/decisions/0011-session-metadata-and-layouts.md）",
          "分からない値は \"unknown\"。住所・実名は書かない。機を動かしたら新しい番号の配置を作る"]


class LayoutError(RuntimeError):
    """配置を読めない・決められない（理由つき）."""


@dataclass(frozen=True)
class Place:
    """1 台を置いた場所."""

    node: int
    x_m: float | None = None  # 原点からの位置 [m]（None = 分からない）
    y_m: float | None = None
    z_m: float | None = None
    yaw_deg: float | None = None  # 液晶の向き [度]（x 軸から反時計回り）
    label: str = meta.UNKNOWN
    surroundings: str = meta.UNKNOWN

    @property
    def xyz(self) -> tuple[float, float, float] | None:
        """座標 [m]（1 つでも分からなければ None）."""
        if self.x_m is None or self.y_m is None or self.z_m is None:
            return None
        return self.x_m, self.y_m, self.z_m


@dataclass(frozen=True)
class Layout:
    """1 つの配置."""

    name: str
    gid: str
    valid_from: datetime  # この時刻から後の記録に当てる
    nodes: dict[int, Place]
    room: str = meta.UNKNOWN
    origin: str = meta.UNKNOWN
    photos: list[str] = field(default_factory=list)

    def distance_m(self, a: int, b: int) -> float | None:
        """2 機の距離 [m]（どちらかの座標が分からなければ None）."""
        p, q = self.nodes.get(a), self.nodes.get(b)
        if p is None or q is None or p.xyz is None or q.xyz is None:
            return None
        return math.dist(p.xyz, q.xyz)


def _number(value: Any) -> float | None:
    """数ならその値、``"unknown"`` なら None."""
    return None if value == meta.UNKNOWN else float(value)


def validate(data: meta.Meta, expected_name: str | None = None) -> list[str]:
    """配置の形を検証し、問題を列挙する（空なら問題なし）."""
    problems = []
    if data.get("schema") != SCHEMA_VERSION:
        problems.append(f"schema: {SCHEMA_VERSION} が必要です: {data.get('schema')!r}")
    name = data.get("layout")
    if not isinstance(name, str) or not NAME_PATTERN.fullmatch(name):
        problems.append(f"layout: L01 の形が必要です: {name!r}")
    elif expected_name is not None and name != expected_name:
        problems.append(f"layout: ファイル名 {expected_name!r} と一致しません: {name!r}")
    if not isinstance(gid := data.get("gid"), str) or not GID_PATTERN.fullmatch(gid):
        problems.append(f"gid: グループ番号（16 進 4 桁）が必要です: {gid!r}")
    try:
        if datetime.fromisoformat(data.get("valid_from", "")).tzinfo is None:
            problems.append("valid_from: タイムゾーンがありません")
    except (TypeError, ValueError):
        problems.append(f"valid_from: ISO 8601 の時刻が必要です: {data.get('valid_from')!r}")
    for key in ("room", "origin"):
        if not isinstance(data.get(key), str):
            problems.append(f"{key}: 文字列が必要です（分からなければ \"unknown\"）")
    if not isinstance(data.get("photos", []), list):
        problems.append("photos: 配列が必要です")
    nodes = data.get("nodes")
    if not isinstance(nodes, list) or not nodes or not all(isinstance(n, dict) for n in nodes):
        return [*problems, "[[nodes]]: 1 つ以上の表が必要です"]
    seen = set()
    for i, node in enumerate(nodes):
        key, n = f"nodes[{i}]", node.get("node")
        if type(n) is not int or not NODE_RANGE[0] <= n <= NODE_RANGE[1]:
            problems.append(f"{key}.node: 機番号 1〜16 が必要です: {n!r}")
        elif n in seen:
            problems.append(f"{key}.node: 機番号 {n} が重なっています")
        seen.add(n)
        for name in (*COORDINATES, "yaw_deg"):
            v = node.get(name, meta.UNKNOWN)
            if v == meta.UNKNOWN:
                continue
            if type(v) not in (int, float) or not math.isfinite(v):
                problems.append(f"{key}.{name}: 数か \"unknown\" が必要です: {v!r}")
            elif name in COORDINATES and abs(v) > MAX_COORDINATE_M:
                problems.append(f"{key}.{name}: 大きすぎます（単位は m）: {v}")
        problems += [f"{key}.{name}: 文字列が必要です" for name in ("label", "surroundings")
                     if not isinstance(node.get(name, meta.UNKNOWN), str)]
    return problems


def load(path: Path) -> Layout:
    """配置を 1 つ読む.

    Raises:
        LayoutError: 読めない・形が違う。
    """
    try:
        data = meta.load_meta(path)
    except (OSError, ValueError) as e:
        raise LayoutError(f"配置を読めません: {path}: {e}") from e
    if problems := validate(data, path.stem):
        raise LayoutError(f"配置の形に問題があります: {path}: " + "; ".join(problems))
    places = {}
    for n in data["nodes"]:
        x, y, z, yaw = (_number(n.get(k, meta.UNKNOWN)) for k in (*COORDINATES, "yaw_deg"))
        places[n["node"]] = Place(n["node"], x, y, z, yaw, n.get("label", meta.UNKNOWN),
                                  n.get("surroundings", meta.UNKNOWN))
    return Layout(data["layout"], data["gid"], datetime.fromisoformat(data["valid_from"]),
                  dict(sorted(places.items())), data["room"], data["origin"],
                  list(data.get("photos", [])))


def load_all(folder: Path) -> list[Layout]:
    """フォルダの配置をすべて読む（番号の順。フォルダが無ければ空）.

    Raises:
        LayoutError: 読めない配置がある。
    """
    return [load(p) for p in sorted(folder.glob("L*.toml"))]


def save(layout: Layout, folder: Path) -> Path:
    """配置を書く（同じ番号があれば上書きしない）.

    Raises:
        LayoutError: 同じ番号がある・形が違う。
        OSError: 書けない。
    """
    def text(v: float | None) -> float | str:
        return meta.UNKNOWN if v is None else v

    data: meta.Meta = {
        "schema": SCHEMA_VERSION, "layout": layout.name, "gid": layout.gid,
        "valid_from": layout.valid_from.isoformat(timespec="seconds"), "room": layout.room,
        "origin": layout.origin, "photos": layout.photos,
        "nodes": [{"node": p.node, "label": p.label, "x_m": text(p.x_m), "y_m": text(p.y_m),
                   "z_m": text(p.z_m), "yaw_deg": text(p.yaw_deg),
                   "surroundings": p.surroundings} for p in layout.nodes.values()]}
    if problems := validate(data, layout.name):
        raise LayoutError("配置の形に問題があります: " + "; ".join(problems))
    path = folder / f"{layout.name}{meta.META_SUFFIX}"
    folder.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as f:
            f.write(meta.dumps_meta(data, HEADER))
    except FileExistsError as e:
        raise LayoutError(f"もうあります（上書きしません）: {path}") from e
    return path


def next_name(layouts: Sequence[Layout]) -> str:
    """次の配置番号（L01 から）."""
    return f"L{max((int(x.name[1:]) for x in layouts), default=0) + 1:02d}"


def latest(layouts: Sequence[Layout], gid: str) -> Layout | None:
    """グループの、いちばん新しい配置."""
    return max((x for x in layouts if x.gid == gid), key=lambda x: x.valid_from, default=None)


def resolve(layouts: Sequence[Layout], gid: str, start: datetime | None,
            chosen: str = AUTO) -> tuple[Layout | None, str]:
    """記録に当てる配置を決める.

    Args:
        layouts: すべての配置。
        gid: 記録のグループ番号。
        start: 記録の始まり（分からなければ None）。
        chosen: メタデータの ``layout``（配置番号か ``auto``）。

    Returns:
        (配置, 決め方か、決められない理由)。
    """
    if chosen != AUTO:
        found = next((x for x in layouts if x.name == chosen), None)
        if found is None:
            return None, f"メタデータにある配置 {chosen} のファイルが無い"
        if found.gid != gid:
            return None, f"メタデータにある配置 {chosen} は別のグループ（{found.gid}）のもの"
        return found, "メタデータで指定"
    if start is None:
        return None, "記録の日時が分からない"
    past = [x for x in layouts if x.gid == gid and x.valid_from <= start]
    if not past:
        return None, "この記録より前から有効な配置が無い"
    last = max(x.valid_from for x in past)
    same = [x for x in past if x.valid_from == last]
    if len(same) > 1:
        return None, f"同じ時刻からの配置が 2 つ以上ある（{'・'.join(x.name for x in same)}）"
    return same[0], "記録の始まりの時刻から"


def distances(layout: Layout) -> list[tuple[int, int, float | None]]:
    """2 機ずつの距離 [m]."""
    nodes = sorted(layout.nodes)
    return [(a, b, layout.distance_m(a, b)) for i, a in enumerate(nodes) for b in nodes[i + 1:]]


def describe(layout: Layout) -> list[str]:
    """人が読む表示."""
    def m(v: float | None) -> str:
        return "不明" if v is None else f"{v:.2f}"

    out = [f"配置 {layout.name}（グループ {layout.gid}・"
           f"{layout.valid_from.isoformat(timespec='seconds')} から）  部屋 {layout.room}",
           f"  原点: {layout.origin}"]
    for p in layout.nodes.values():
        yaw = "不明" if p.yaw_deg is None else f"{p.yaw_deg:g}°"
        out.append(f"  N{p.node}（{p.label}）: x {m(p.x_m)}  y {m(p.y_m)}  z {m(p.z_m)} m  "
                   f"向き {yaw}  周り {p.surroundings}")
    out += [f"  N{a} – N{b}: {'座標が無いので不明' if d is None else f'{d:.2f} m'}"
            for a, b, d in distances(layout)]
    return out


def parse_place(text: str) -> Place:
    """``N1=1.20,3.40,0.70[,90]``（x, y, z [m]、向き [度]。分からない値は ``-``）を読む.

    Raises:
        ValueError: 形が違う。
    """
    name, sep, values = text.partition("=")
    digits = name.strip().upper().removeprefix("N")
    parts = [v.strip() for v in values.split(",")]
    if not sep or not digits.isdecimal() or len(parts) not in (3, 4):
        raise ValueError(f"N1=x,y,z か N1=x,y,z,向き の形が必要です: {text}")
    try:
        numbers = [None if v == SKIP else float(v) for v in parts]
    except ValueError as e:
        raise ValueError(f"数か {SKIP} が必要です: {text}") from e
    x, y, z, yaw = [*numbers, None][:4]
    return Place(int(digits), x, y, z, yaw)


def ask(prompt: str, default: str, read: Callable[[str], str] = input) -> str:
    """1 つ尋ねる（空なら default）."""
    return read(f"{prompt} [{default}]: ").strip() or default


def ask_number(prompt: str, default: float | None,
               read: Callable[[str], str] = input) -> float | None:
    """数を尋ねる（``-`` は分からない。数でなければ聞き直す）."""
    while True:
        text = ask(prompt, SKIP if default is None else f"{default:g}", read)
        if text == SKIP:
            return None
        try:
            value = float(text)
        except ValueError:
            value = math.nan
        if math.isfinite(value):
            return value
        print(f"数か {SKIP}（分からない）を入れてください")


def ask_place(place: Place, read: Callable[[str], str] = input) -> Place:
    """1 台の場所を順に尋ねる（空のまま Enter なら、前の値を使う）."""
    print(f"N{place.node}（分からない値は {SKIP}）")
    return replace(
        place, label=ask("  呼び名（例: window）", place.label, read),
        x_m=ask_number("  x [m]", place.x_m, read), y_m=ask_number("  y [m]", place.y_m, read),
        z_m=ask_number("  高さ z [m]", place.z_m, read),
        yaw_deg=ask_number("  液晶の向き [度・x 軸から反時計回り]", place.yaw_deg, read),
        surroundings=ask("  周りの様子（例: 木の机の上）", place.surroundings, read))
