"""グループへの登録（csi-node。docs/decisions/0010 の 3）.

各機を 1 回だけグループに登録する。設定は基板の NVS に残り、以後は電源を入れるだけで合流する。

1. グループ番号と鍵を乱数で作り、**先に PC に控える**（``save``。鍵は電波に流さないので、
   控えが無いと 1 台足すたびに全機の鍵を作り直すことになる）
2. 1 台ずつ ``GROUPSET`` で、番号・機番号・MAC の一覧・起動回数の初期値・鍵を置く。基板は再起動する
3. ``WHO`` で、登録が効いて起動回数が初期値より大きいことを確かめる

- 控えの置き場は ``~/.config/csikit/groups/<番号>.json``（環境変数 ``CSIKIT_CONFIG_DIR`` で
  変えられる）。リポジトリの外に置き、本人だけが読める権限にする
  （Windows では利用者のフォルダの権限に従う）
- 鍵は画面・例外の文・repr に出さない
- 起動回数の初期値は登録のときの UNIX 秒。書き込み直しで NVS が消えても、前より大きい値から始まる。
  PC の時計が戻っていて前の値以下になるなら、登録せずに止める
- 書き込み直すと基板の登録は消える。元のグループは、書き込む前に読んだ番号（``gid``）か、
  控えの中の MAC から探す。つないでいない機は一覧に残す（外すのは ``without`` だけ）
- 1 台だけのグループには、実在しない「仮の相手」（``dummy_mac``）を付ける。基板は 2 台以上の一覧しか
  受け付けないため。本物の機を足すと、仮の相手と入れ替わる
- 足す・外す・交換するときは、版を 1 つ上げた一覧を 1 台に渡せば、電波で全機に配られる
  （``ROSTER``。鍵は変わらないので含まない）

失敗時の挙動: 時計が戻っている・台数が範囲外・控えが読めないときは GroupError、基板が断った・
答えないときは pairing.PairError（どちらも理由つき）。
途中で止まったら、同じ命令をもう一度実行すればよい。
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from csikit import pairing, ports

MAX_NODES = 16  # 1 グループの上限 [台]（firmware/shared/CsiGroup の MAX_NODES）
MIN_NODES = 2  # 基板が受け付ける一覧の下限 [台]（仮の相手も数える）
# 仮の相手の MAC の先頭（組織が管理しない番号。ESP32 の工場出荷の MAC とは重ならない）
DUMMY_PREFIX = "02ffffffff"
GID_BYTES = 2  # グループ番号の長さ [byte]
STORE_SCHEMA = 1  # 控えの形の版
CONFIG_ENV = "CSIKIT_CONFIG_DIR"
DIR_MODE = 0o700
FILE_MODE = 0o600
UNGROUPED_GID = "0000"
_GID = re.compile(r"^[0-9a-f]{4}$")
_MAC = re.compile(r"^[0-9a-f]{12}$")
_KEY = re.compile(r"^[0-9a-f]{32}$")


class GroupError(RuntimeError):
    """グループを作れない・登録できない."""


@dataclass(frozen=True)
class Group:
    """グループの控え（鍵は repr に出さない）."""

    gid: str  # グループ番号（16 進 4 桁）
    members: dict[int, str]  # 機番号 → MAC（12 桁の 16 進）
    key: str = field(repr=False)
    roster: int = 1  # 一覧の版（登録し直すたびに 1 増やす）
    boot_init: int = 0  # 最後に置いた起動回数の初期値（UNIX 秒）

    @property
    def dummies(self) -> frozenset[int]:
        """仮の相手の機番号（いなければ空）."""
        return frozenset(n for n, mac in self.members.items() if is_dummy(mac))

    @property
    def real(self) -> dict[int, str]:
        """本物の機だけの一覧（機番号 → MAC）."""
        return {n: mac for n, mac in self.members.items() if not is_dummy(mac)}


def dummy_mac(node: int) -> str:
    """仮の相手の MAC."""
    return f"{DUMMY_PREFIX}{node:02x}"


def is_dummy(mac: str) -> bool:
    """仮の相手の MAC か."""
    return mac.startswith(DUMMY_PREFIX)


def pad(members: dict[int, str]) -> dict[int, str]:
    """本物が 1 台だけなら、空いた小さい番号に仮の相手を付ける（2 台以上なら仮の相手を除く）."""
    out = {n: mac for n, mac in members.items() if not is_dummy(mac)}
    if len(out) < MIN_NODES:
        node = next(n for n in range(1, MAX_NODES + 1) if n not in out)
        out[node] = dummy_mac(node)
    return dict(sorted(out.items()))


def config_dir() -> Path:
    """控えの置き場."""
    env = os.environ.get(CONFIG_ENV)
    return Path(env) if env else Path.home() / ".config" / "csikit"


def store_path(gid: str, base: Path | None = None) -> Path:
    """グループの控えのファイル.

    Raises:
        GroupError: 番号の形が違う（ファイル名に使うため）。
    """
    if not _GID.match(gid):
        raise GroupError(f"グループ番号の形が違う: {gid!r}（16 進 4 桁）")
    return (base if base is not None else config_dir()) / "groups" / f"{gid}.json"


def save(group: Group, base: Path | None = None) -> Path:
    """控えを書く（本人だけが読める権限で作り、書き終えてから置き換える）."""
    path = store_path(group.gid, base)
    path.parent.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
    body = {"schema": STORE_SCHEMA, "gid": group.gid, "roster": group.roster,
            "boot_init": group.boot_init, "key": group.key,
            "members": {str(n): mac for n, mac in sorted(group.members.items())}}
    tmp = path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)  # 前に途中で止まった残り（権限を引き継がないように消す）
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(body, f, indent=1)
    os.replace(tmp, path)
    return path


def load(gid: str, base: Path | None = None) -> Group | None:
    """控えを読む（無ければ None）.

    Raises:
        GroupError: 壊れている・形が違う（中身は文に含めない）。
    """
    path = store_path(gid, base)
    if not path.is_file():
        return None
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
        group = Group(gid=body["gid"], key=body["key"], roster=int(body["roster"]),
                      boot_init=int(body["boot_init"]),
                      members={int(n): str(mac) for n, mac in body["members"].items()})
        ok = (body["schema"] == STORE_SCHEMA and group.gid == gid and bool(_KEY.match(group.key))
              and all(1 <= n <= MAX_NODES and _MAC.match(m) for n, m in group.members.items()))
    except (ValueError, KeyError, TypeError, AttributeError):
        ok = False
    if not ok:
        raise GroupError(f"グループの控えが壊れています: {path}"
                         "（--new-key で新しいグループを作れます）")
    return group


def saved(base: Path | None = None) -> list[Group]:
    """控えのあるグループ（新しく登録した順。壊れた控えは除く）."""
    found = []
    for path in ((base if base is not None else config_dir()) / "groups").glob("*.json"):
        try:
            g = load(path.stem, base)
        except GroupError:
            continue
        if g is not None:
            found.append(g)
    return sorted(found, key=lambda g: g.boot_init, reverse=True)


def candidates(macs: Sequence[str], base: Path | None = None) -> list[Group]:
    """控えのうち、``macs`` のどれかが入っているグループ（新しく登録した順）."""
    return [g for g in saved(base) if set(macs) & set(g.members.values())]


def describe(group: Group) -> str:
    """グループを選んでもらうための 1 行（鍵・MAC は出さない）."""
    when = datetime.fromtimestamp(group.boot_init).strftime("%Y-%m-%d %H:%M")
    return f"{group.gid}（{len(group.members)} 台・最後の登録 {when}）"


def pick_gid(macs: Sequence[str], gids: set[str], base: Path | None = None) -> str | None:
    """どのグループに登録するかを決める.

    Args:
        macs: 登録する基板。
        gids: 基板に残っている（か、書き込む前に残っていた）グループ番号。
        base: 控えの置き場（テスト用）。

    Returns:
        グループ番号。手がかりが無ければ None（新しく作る）。

    Raises:
        GroupError: 別々のグループが混ざっている・控えの候補が 2 つ以上ある。
    """
    if len(gids) > 1:
        raise GroupError(f"別々のグループの基板が混ざっています（{', '.join(sorted(gids))}）。"
                         "まとめ直すなら --new-key を付ける")
    if gids:
        return next(iter(gids))
    found = candidates(macs, base)
    if len(found) > 1:
        raise GroupError("基板に登録が残っておらず、控えに候補が "
                         f"{len(found)} つあります: {'、'.join(describe(g) for g in found)}。"
                         "--gid <番号> で選ぶか、新しく作るなら --new-key を付ける")
    return found[0].gid if found else None


def need(gid: str, base: Path | None = None) -> Group:
    """控えを読む.

    Raises:
        GroupError: 控えが無い・壊れている。
    """
    found = load(gid, base)
    if found is None:
        raise GroupError(f"グループ {gid} の控えがこの PC にありません。"
                         "全機をつないで --new-key で作り直してください")
    return found


def assign(macs: Sequence[str], previous: dict[int, str]) -> dict[int, str]:
    """機番号を割り当てる（前にいた MAC は同じ番号、新しい MAC は空いた小さい番号）.

    前の一覧の機は、今つないでいなくても残す。仮の相手の番号は、空いているものとして使う。
    1 台だけなら仮の相手を付ける。

    Raises:
        GroupError: 台数が範囲外・MAC の形が違う・重なる。
    """
    if len(set(macs)) != len(macs) or not all(_MAC.match(m) for m in macs):
        raise GroupError("MAC の形が違うか、同じ基板が 2 回出てきました")
    out = {n: mac for n, mac in previous.items() if not is_dummy(mac)}
    new = [mac for mac in macs if mac not in out.values()]
    if not 1 <= len(out) + len(new) <= MAX_NODES:
        raise GroupError(f"グループは 1〜{MAX_NODES} 台です"
                         f"（今は {len(out) + len(new)} 台）")
    free = [n for n in range(1, MAX_NODES + 1) if n not in out]
    out.update(zip(free, new, strict=False))
    return pad(out)


def next_boot_init(boards: Sequence[ports.Board], previous: Group | None,
                   now: Callable[[], float] = time.time) -> int:
    """登録するときに置く起動回数の初期値（今の UNIX 秒）.

    Raises:
        GroupError: 時計が戻っている（前の起動回数と重なる）。
    """
    boot_init = int(now())
    floor = max([b.boot for b in boards] + ([previous.boot_init] if previous else []))
    if boot_init <= floor:
        raise GroupError(f"PC の時計（{boot_init}）が、基板の起動回数（{floor}）より前です。"
                         "PC の日時を直してから、もう一度実行してください")
    return boot_init


def next_roster(previous: Group, seen: int = 0) -> int:
    """次の一覧の版（控えと、基板が使っている版 ``seen`` のどちらよりも新しくする）.

    Raises:
        GroupError: 基板の方が新しい（別の PC で変えた。古い控えで配ると、足した機が外れる）。
    """
    if seen > previous.roster:
        raise GroupError(f"この PC の控え（版 {previous.roster}）が、基板の一覧（版 {seen}）より"
                         "古いです。最後に登録した PC で実行してください")
    return previous.roster + 1


def with_member(previous: Group, board: ports.Board, node: int | None = None, seen: int = 0,
                now: Callable[[], float] = time.time) -> Group:
    """1 台を足した（``node`` があれば、その番号の機と交換した）グループ.

    Raises:
        GroupError: 満員・番号が無い・もう別の番号で入っている・時計が戻っている。
    """
    members = dict(previous.members)
    if node is not None:
        if node not in members:
            raise GroupError(f"N{node} はグループ {previous.gid} にいません")
        others = {mac: n for n, mac in members.items() if n != node}
        if board.mac in others:
            raise GroupError(f"つないだ基板は、もう N{others[board.mac]} として入っています。"
                             f"先に uv run csikit mesh remove N{others[board.mac]}")
        members[node] = board.mac
    return replace(previous, members=assign([board.mac], members),
                   roster=next_roster(previous, seen),
                   boot_init=next_boot_init([board], previous, now))


def without(previous: Group, node: int, seen: int = 0) -> Group:
    """1 台を外したグループ（残りが 1 台なら、仮の相手が付く）.

    Raises:
        GroupError: 番号が無い・最後の 1 台。
    """
    if node not in previous.real:
        raise GroupError(f"N{node} はグループ {previous.gid} にいません")
    members = {n: mac for n, mac in previous.real.items() if n != node}
    if not members:
        raise GroupError(f"N{node} は最後の 1 台です。"
                         "登録を消すなら uv run csikit unpair --port <ポート>")
    return replace(previous, members=pad(members), roster=next_roster(previous, seen))


def swapped(previous: Group, a: int, b: int, boards: Sequence[ports.Board],
            now: Callable[[], float] = time.time) -> Group:
    """2 台の機番号を入れ替えたグループ（番号と鍵はそのまま）.

    全機をつないで登録し直す形だけにする（一部の機だけ番号が変わり、同じ番号の機が 2 台になる間を
    作らないため）。

    Raises:
        GroupError: 同じ番号・番号が無い・全機がつながっていない・時計が戻っている。
    """
    if a == b:
        raise GroupError(f"同じ機番号です: N{a}")
    for node in (a, b):
        if node not in previous.members:
            raise GroupError(f"N{node} はグループ {previous.gid} にいません")
    here = {x.mac for x in boards}
    if away := [n for n, mac in previous.real.items() if mac not in here]:
        raise GroupError("入れ替えるときは、グループの全機を USB でつないでください"
                         f"（つないでいない機: {'・'.join(f'N{n}' for n in away)}）")
    members = dict(previous.members)
    members[a], members[b] = members[b], members[a]
    return replace(previous, members=members,
                   roster=next_roster(previous, max(x.roster for x in boards)),
                   boot_init=next_boot_init(boards, previous, now))


def plan(boards: Sequence[ports.Board], new_key: bool = False, base: Path | None = None,
         now: Callable[[], float] = time.time, gid: str | None = None) -> Group:
    """つながっている csi-node から、登録する内容を決める（まだ何も書かない）.

    前のグループが分かり控えがあれば、番号と鍵と、つないでいない機を引き継ぐ。無ければ新しく作る。

    Args:
        boards: 登録する基板。
        new_key: 前のグループを使わず、新しく作る。
        base: 控えの置き場（テスト用）。
        now: 今の UNIX 秒（テスト用）。
        gid: 使うグループ番号（書き込む前に読んだもの。無ければ、基板と控えから決める）。

    Raises:
        GroupError: csi-node でない機がある・別々のグループが混ざっている・控えが無い・
            時計が戻っている。
    """
    if any(b.role != "node" for b in boards):
        raise GroupError("csi-node 以外のファームの基板があります"
                         "（csikit flash --group で書き込む）")
    macs = [b.mac for b in boards]
    gids = {b.gid for b in boards if b.paired and b.gid != UNGROUPED_GID}
    previous: Group | None = None
    if not new_key:
        chosen = gid if gid is not None else pick_gid(macs, gids, base)
        previous = need(chosen, base) if chosen is not None else None
    boot_init = next_boot_init(boards, previous, now)
    members = assign([b.mac for b in boards], previous.members if previous else {})
    if previous is not None:
        seen = max((b.roster for b in boards if b.gid == previous.gid), default=0)
        return Group(gid=previous.gid, key=previous.key, members=members,
                     roster=next_roster(previous, seen), boot_init=boot_init)
    fresh = UNGROUPED_GID
    while fresh == UNGROUPED_GID or store_path(fresh, base).exists():
        fresh = secrets.token_hex(GID_BYTES)
    return Group(gid=fresh, key=pairing.new_key(), members=members, boot_init=boot_init)


def roster_command(group: Group) -> str:
    """新しい一覧を渡す ``ROSTER`` の行（改行なし。鍵は含まない）."""
    members = ",".join(f"{n}={mac}" for n, mac in sorted(group.members.items()))
    return f"ROSTER {group.roster} {members}"


def groupset_command(group: Group, node: int) -> str:
    """``GROUPSET`` の行を作る（改行なし。鍵を含むので表示しない）."""
    members = ",".join(f"{n}={mac}" for n, mac in sorted(group.members.items()))
    return f"GROUPSET {group.gid} {node} {group.roster} {members} {group.boot_init} {group.key}"


def wait_registered(board: ports.Board, group: Group, node: int,
                    identify: Callable[[str], ports.Board | None] = ports.identify,
                    clock: Callable[[], float] = time.monotonic,
                    sleep: Callable[[float], None] = time.sleep) -> ports.Board:
    """再起動を待ち、登録が効いたことを ``WHO`` で確かめる.

    Raises:
        pairing.PairError: 時間内に答えない・登録の内容が違う・起動回数が進んでいない。
    """
    deadline = clock() + pairing.REBOOT_TIMEOUT_SEC
    last: ports.Board | None = None
    while clock() < deadline:
        sleep(pairing.POLL_INTERVAL_SEC)
        try:
            last = identify(board.port)
        except OSError:
            continue  # 再起動の間は USB が付き直してポートが一瞬消えることがある
        if last is not None and last.paired:
            break
    if last is None:
        raise pairing.PairError(f"{board.port}: 再起動後 {pairing.REBOOT_TIMEOUT_SEC:.0f} 秒以内に"
                                " WHO に答えない")
    if (last.mac, last.paired, last.gid, last.node) != (board.mac, True, group.gid, node):
        raise pairing.PairError(f"{board.port}: 登録が効いていない（paired={last.paired}・"
                                f"グループ {last.gid}・機番号 {last.node}）")
    if last.boot <= group.boot_init:
        raise pairing.PairError(f"{board.port}: 起動回数が進んでいない（{last.boot}）")
    return last


def register(boards: Sequence[ports.Board], group: Group, base: Path | None = None,
             opener: ports.Opener = ports.open_no_reset,
             identify: Callable[[str], ports.Board | None] = ports.identify,
             clock: Callable[[], float] = time.monotonic,
             sleep: Callable[[float], None] = time.sleep) -> list[ports.Board]:
    """控えを書いてから、つないだ機に登録し、確かめる（つないでいない機には電波で伝わる）.

    Returns:
        確かめた後の基板（機番号の順）。

    Raises:
        pairing.PairError: 断られた・確かめた結果が合わない。
    """
    save(group, base)
    by_mac = {b.mac: b for b in boards}
    here = {node: mac for node, mac in group.members.items() if mac in by_mac}
    for node, mac in here.items():
        pairing.send_secret(by_mac[mac], groupset_command(group, node), opener, clock, sleep)
    return [wait_registered(by_mac[mac], group, node, identify, clock, sleep)
            for node, mac in here.items()]
