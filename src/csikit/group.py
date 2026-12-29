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
- 段階 1 では、足す・外すときも全機を USB でつないで登録し直す（一覧の電波での配布は段階 3）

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
from dataclasses import dataclass, field
from pathlib import Path

from csikit import pairing, ports

MAX_NODES = 16  # 1 グループの上限 [台]（firmware/shared/CsiGroup の MAX_NODES）
MIN_NODES = 2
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


def assign(macs: Sequence[str], previous: dict[int, str]) -> dict[int, str]:
    """機番号を割り当てる（前にいた MAC は同じ番号、新しい MAC は空いた小さい番号）.

    Raises:
        GroupError: 台数が範囲外・MAC の形が違う・重なる。
    """
    if not MIN_NODES <= len(macs) <= MAX_NODES:
        raise GroupError(f"グループは {MIN_NODES}〜{MAX_NODES} 台です"
                         f"（見つかったのは {len(macs)} 台）")
    if len(set(macs)) != len(macs) or not all(_MAC.match(m) for m in macs):
        raise GroupError("MAC の形が違うか、同じ基板が 2 回出てきました")
    known = {mac: n for n, mac in previous.items() if mac in macs}
    free = iter(n for n in range(1, MAX_NODES + 1) if n not in known.values())
    out = {}
    for mac in macs:
        out[known[mac] if mac in known else next(free)] = mac
    return dict(sorted(out.items()))


def plan(boards: Sequence[ports.Board], new_key: bool = False, base: Path | None = None,
         now: Callable[[], float] = time.time) -> Group:
    """つながっている csi-node から、登録する内容を決める（まだ何も書かない）.

    全機が同じグループにいて控えがあれば、番号と鍵を引き継ぐ。無ければ新しく作る。

    Raises:
        GroupError: csi-node でない機がある・別々のグループが混ざっている・控えが無い・
            時計が戻っている。
    """
    if any(b.role != "node" for b in boards):
        raise GroupError("csi-node 以外のファームの基板があります"
                         "（csikit flash --group で書き込む）")
    gids = {b.gid for b in boards if b.paired and b.gid != UNGROUPED_GID}
    previous: Group | None = None
    if not new_key and gids:
        if len(gids) > 1:
            raise GroupError(f"別々のグループの基板が混ざっています（{', '.join(sorted(gids))}）。"
                             "まとめ直すなら --new-key を付ける")
        gid = next(iter(gids))
        previous = load(gid, base)
        if previous is None:
            raise GroupError(f"グループ {gid} の控えがこの PC にありません。"
                             "全機をつないで --new-key で作り直してください")
    boot_init = int(now())
    floor = max([b.boot for b in boards] + ([previous.boot_init] if previous else []))
    if boot_init <= floor:
        raise GroupError(f"PC の時計（{boot_init}）が、基板の起動回数（{floor}）より前です。"
                         "PC の日時を直してから、もう一度実行してください")
    members = assign([b.mac for b in boards], previous.members if previous else {})
    if previous is not None:
        return Group(gid=previous.gid, key=previous.key, members=members,
                     roster=previous.roster + 1, boot_init=boot_init)
    gid = UNGROUPED_GID
    while gid == UNGROUPED_GID or store_path(gid, base).exists():
        gid = secrets.token_hex(GID_BYTES)
    return Group(gid=gid, key=pairing.new_key(), members=members, boot_init=boot_init)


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
    """控えを書いてから、全機に登録し、確かめる.

    Returns:
        確かめた後の基板（機番号の順）。

    Raises:
        pairing.PairError: 断られた・確かめた結果が合わない。
    """
    save(group, base)
    by_mac = {b.mac: b for b in boards}
    for node, mac in group.members.items():
        pairing.send_secret(by_mac[mac], groupset_command(group, node), opener, clock, sleep)
    return [wait_registered(by_mac[mac], group, node, identify, clock, sleep)
            for node, mac in group.members.items()]
