"""``csikit place``: 機を置いた場所の登録・表示・記録との結びつけ（ADR 0011）.

    uv run csikit place new                        # 順に答えて、今からの配置を作る
    uv run csikit place new --sid 7f3a91c2         # もう取った記録の、始まりからの配置を作る
    uv run csikit place new --from L01 --moved N2  # L01 を写し、動かした N2 だけ尋ねる
    uv run csikit place new --node N1=0,0,0.7 --node N2=3.2,0,0.7,180 --no-ask
    uv run csikit place show [L01]                 # 一覧・座標と距離
    uv run csikit place set 7f3a91c2 L01           # 記録の配置を指定する（auto で時刻から決め直す）

失敗時の挙動: 決められない・形が違うときは LayoutError（何も書かない）。
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from csikit import group, layout, merge, meta, sessions
from csikit.layout import Layout, LayoutError, Place

RAW_DIR = Path("data") / "raw"
META_DIR = Path("data") / "meta"
# 記録の始まりは、ファイルの見出しと、まとめた時計とで少しずれるので、配置はこれだけ早く始める [sec]
START_MARGIN_SEC = 5


def node_number(text: str) -> int:
    """機番号の引数（``N2`` か ``2``）."""
    digits = text.upper().removeprefix("N")
    if not digits.isdecimal() or not 1 <= int(digits) <= group.MAX_NODES:
        raise argparse.ArgumentTypeError(f"機番号は N1〜N{group.MAX_NODES}: {text}")
    return int(digits)


def _infos(raw_dir: Path, sid: str) -> list[sessions.FileInfo]:
    """記録のファイルを読む.

    Raises:
        LayoutError: その sid の記録が無い。
    """
    nodes = merge.find(raw_dir).get(sid)
    if nodes is None:
        raise LayoutError(f"sid {sid} の記録がありません: {raw_dir}")
    return [sessions.scan(p) for paths in nodes.values() for p in paths]


def _start(args: argparse.Namespace, infos: list[sessions.FileInfo]) -> datetime:
    """配置が有効になる時刻を決める.

    Raises:
        LayoutError: 時刻を読めない・記録の日時が分からない。
    """
    if args.valid_from is not None:
        try:
            return datetime.fromisoformat(args.valid_from).astimezone()
        except ValueError as e:
            raise LayoutError(f"--valid-from は 2027-01-15T13:30 の形で: {args.valid_from}") from e
    if not infos:
        return datetime.now().astimezone().replace(microsecond=0)
    starts = [i.start for i in infos if i.start is not None]
    if not starts:
        raise LayoutError("記録の日時が分かりません。--valid-from で時刻を指定してください")
    return (min(starts) - timedelta(seconds=START_MARGIN_SEC)).replace(microsecond=0)


def _group_of(args: argparse.Namespace, infos: list[sessions.FileInfo], source: Layout | None,
              layouts: list[Layout]) -> tuple[str, list[int]]:
    """グループ番号と機番号を決める（記録 → 写す配置 → --gid → 控えか配置が 1 つだけならそれ）.

    Raises:
        LayoutError: 決められない。
        group.GroupError: 控えを読めない。
    """
    if infos:
        return infos[0].gid, sorted({n for i in infos for n in i.macs})
    if source is not None:
        return source.gid, sorted(source.nodes)
    gid = args.gid
    if gid is None:
        known = {x.gid for x in layouts} or {g.gid for g in group.saved()}
        if len(known) != 1:
            raise LayoutError("どのグループの配置か決められません。"
                              "--gid <番号> か --sid <記録> で指定してください")
        gid = known.pop()
    return gid, sorted(group.need(gid).members)


def cmd_new(args: argparse.Namespace, read: Callable[[str], str] = input) -> int:
    """配置を作る."""
    layouts = layout.load_all(args.layouts)
    source = None
    if args.source is not None:
        source = next((x for x in layouts if x.name == args.source), None)
        if source is None:
            raise LayoutError(f"配置 {args.source} がありません: {args.layouts}")
    infos = _infos(args.dir, args.sid) if args.sid else []
    gid, members = _group_of(args, infos, source, layouts)
    if source is not None and source.gid != gid:
        raise LayoutError(f"{source.name} はグループ {source.gid} の配置です（記録は {gid}）")
    given = {}
    for text in args.node or []:
        try:
            p = layout.parse_place(text)
        except ValueError as e:
            raise LayoutError(f"--node: {e}") from e
        given[p.node] = p
    if strange := (set(given) | set(args.moved or [])) - set(members):
        raise LayoutError(f"グループ {gid} にいない機番号: "
                          + "・".join(f"N{n}" for n in sorted(strange)))
    if source is not None and not args.moved and not given:
        raise LayoutError("--from には、動かした機を --moved N2 か --node N2=x,y,z で"
                          "付けてください")
    begin = _start(args, infos)
    old = source.nodes if source is not None else {}
    room = args.room or (source.room if source else meta.UNKNOWN)
    origin = args.origin or (source.origin if source else meta.UNKNOWN)
    if not args.no_ask and source is None:
        print("部屋は呼び名だけを書いてください（住所・実名は書かない）")
        room = args.room or layout.ask("部屋の呼び名（例: room-A）", room, read)
        origin = args.origin or layout.ask(
            "座標の原点と軸（例: 入口から見て左奥の床の角。x は窓側、y は廊下側、z は上）",
            origin, read)
    places: dict[int, Place] = {}
    for n in members:
        before = old.get(n, Place(n))
        if n in given:
            p = given[n]
            places[n] = replace(before, x_m=p.x_m, y_m=p.y_m, z_m=p.z_m,
                                yaw_deg=before.yaw_deg if p.yaw_deg is None else p.yaw_deg)
        elif n in (args.moved or []) and args.no_ask:
            places[n] = Place(n, label=before.label)  # 動かしたが、測っていない
        elif not args.no_ask and (source is None or n in (args.moved or [])):
            places[n] = layout.ask_place(before, read)
        else:
            places[n] = before
    new = Layout(layout.next_name(layouts), gid, begin, places, room, origin)
    path = layout.save(new, args.layouts)
    print("\n".join(layout.describe(new)))
    print(f"書いた: {path}（直すときは、このファイルを書き換える）")
    print(f"{begin.isoformat(timespec='seconds')} から後のグループ {gid} の記録に当てます。"
          "まとめ直すと反映されます（uv run csikit merge <sid>）")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    """配置を表示する."""
    layouts = layout.load_all(args.layouts)
    if args.name is None:
        if not layouts:
            print(f"配置はまだありません: {args.layouts}（uv run csikit place new で作る）")
        for x in layouts:
            print(f"{x.name}  グループ {x.gid}  {x.valid_from.isoformat(timespec='seconds')} から  "
                  f"部屋 {x.room}  {'・'.join(f'N{n}' for n in x.nodes)}")
        return 0
    found = next((x for x in layouts if x.name == args.name), None)
    if found is None:
        raise LayoutError(f"配置 {args.name} がありません: {args.layouts}")
    print("\n".join(layout.describe(found)))
    return 0


def cmd_set(args: argparse.Namespace) -> int:
    """記録の配置を指定する."""
    if args.name != layout.AUTO:
        found = next((x for x in layout.load_all(args.layouts) if x.name == args.name), None)
        if found is None:
            raise LayoutError(f"配置 {args.name} がありません: {args.layouts}")
    if not sessions.meta_path(args.meta_dir, args.sid).exists():
        nodes = merge.find(args.dir).get(args.sid)
        if nodes is None:
            raise LayoutError(f"sid {args.sid} のメタデータも記録もありません")
        for paths in nodes.values():
            for p in paths:
                sessions.write_draft(p, args.meta_dir)
    try:
        path = sessions.set_layout(args.meta_dir, args.sid, args.name)
    except ValueError as e:
        raise LayoutError(str(e)) from e
    print(f"{args.sid} の配置を {args.name} にしました（{path}）。"
          f"uv run csikit merge {args.sid} で反映されます")
    return 0


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """``csikit place`` の引数を足す."""
    p = sub.add_parser("place", help="機を置いた場所を登録する（記録の後からでもよい）")
    place_sub = p.add_subparsers(dest="place_command", required=True)
    n = place_sub.add_parser("new", help="配置を作る（機を動かしたら、毎回新しく作る）")
    n.add_argument("--sid", help="この記録の始まりから有効にする（既定: 今から）")
    n.add_argument("--valid-from", help="有効になる時刻（例: 2027-01-15T13:30）")
    n.add_argument("--from", dest="source", metavar="L01", help="写す配置")
    n.add_argument("--moved", nargs="+", type=node_number, metavar="N2", help="動かした機")
    n.add_argument("--node", action="append", metavar="N1=x,y,z[,向き]",
                   help="座標 [m] と向き [度]（分からない値は -。機ごとに付ける）")
    n.add_argument("--room", help="部屋の呼び名（住所・実名は書かない）")
    n.add_argument("--origin", help="座標の原点と軸の説明")
    n.add_argument("--gid", help="グループの番号（既定: 記録・配置・控えから決める）")
    n.add_argument("--no-ask", action="store_true", help="尋ねない（渡していない値は不明にする）")
    n.set_defaults(func=cmd_new)
    s = place_sub.add_parser("show", help="配置の一覧・座標と距離を出す")
    s.add_argument("name", nargs="?", help="配置番号（省くと一覧）")
    s.set_defaults(func=cmd_show)
    t = place_sub.add_parser("set", help="記録の配置を指定する")
    t.add_argument("sid", help="記録の番号")
    t.add_argument("name", help=f"配置番号（{layout.AUTO} = 記録の時刻から決める）")
    t.set_defaults(func=cmd_set)
    for q in (n, s, t):
        q.add_argument("--layouts", type=Path, default=layout.DEFAULT_DIR,
                       help="配置の置き場（既定: %(default)s）")
        q.add_argument("--dir", type=Path, default=RAW_DIR,
                       help="記録の置き場（既定: %(default)s）")
        q.add_argument("--meta-dir", type=Path, default=META_DIR,
                       help="メタデータの置き場（既定: %(default)s）")
