"""キットの入口（uv run csikit <命令>）.

    uv run csikit doctor                     # 点検（足りないもの・直し方を表示）
    uv run csikit flash                      # 2 台に書き込み、組ませる
    uv run csikit flash --pair-only          # 書き込まずに組ませ直す
    uv run csikit monitor                    # 受信のモニタ（振幅・レート・欠け・RSSI）
    uv run csikit record --duration 60 --label empty   # 記録（scripts/capture_csi.py）
    uv run csikit channel 6                  # 2 台のチャンネルを変える（再起動すると 11 に戻る）
    uv run csikit txpower 8                  # 送信機の出力を変える [dBm]（再起動すると既定に戻る）
    uv run csikit unpair                     # 組（相手の MAC と鍵）を消す（人に渡す前に）
    uv run csikit flash --group              # 送受を兼ねるファームを全機に書き、グループに登録する
    uv run csikit mesh status                # グループの全機が電波で見えるか
    uv run csikit mesh add                   # つないだ 1 台をグループに足す（ほかへは電波で伝わる）
    uv run csikit mesh replace N2            # つないだ 1 台を、N2 と交換する
    uv run csikit mesh remove N3             # N3 をグループから外す
    uv run csikit mesh swap N1 N3            # 2 台の機番号を入れ替える（全機をつなぐ）
    uv run csikit mesh set txpower 8 --all   # つないだ機の設定を変える（1 台なら --node N2）
    uv run csikit mesh start / stop          # 全機の SD の記録を始める / 止める
    uv run csikit mesh mark door             # 全機の記録に印（door）を付ける
    uv run csikit mesh check <記録.csv> …    # 取り込んだ記録の、無い行の理由を数える
    uv run csikit merge [<sid>]              # 同じ記録の全機のファイルを 1 つの表にまとめ、照合する
    uv run csikit mesh set role rx --node N3 # その 1 台は電波を出さず、受けるだけにする

ポートは指定しなければ ``WHO`` で探す。どの命令も受信機をリセットしない（record は ``--reset`` を
付けたときだけリセットする）。record は残りの引数を scripts/capture_csi.py にそのまま渡す
（例: ``csikit record … --no-meta``）。多機能のビューアは scripts/live_csi.py。

失敗時の挙動: 想定した失敗（ポートが無い・M5Stack Basic が答えない・書き込みや組ませる手順の
失敗）は、理由と直し方を表示して終了コード 1 で終わる。
"""

from __future__ import annotations

import argparse
import importlib
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path

from csikit import (
    control,
    doctor,
    flash,
    group,
    io,
    layout,
    merge,
    mesh,
    meta,
    pairing,
    place,
    ports,
    reception,
    sessions,
)

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"


class CliError(RuntimeError):
    """利用者に見せる失敗（理由と直し方）."""


def find_role(role: str) -> ports.Board:
    """役割（tx/rx）の M5Stack Basic をポートから探す.

    Raises:
        CliError: 見つからない・2 台以上ある。
    """
    boards, silent = ports.find_boards(ports.list_ports())
    return require_role(boards, silent, role)


def require_role(boards: Sequence[ports.Board], silent: dict[str, str], role: str) -> ports.Board:
    """見つけた M5Stack Basic から、役割（tx/rx）の 1 台を選ぶ.

    Raises:
        CliError: 見つからない・2 台以上ある。
    """
    board = ports.pick_role(boards, role)
    if board is None and role == "rx":
        nodes = [b for b in boards if b.role == "node" and b.receives]
        if len(nodes) == 1:
            return nodes[0]
        if nodes:
            found = ", ".join(f"{b.port}={doctor.board_name(b)}" for b in nodes)
            raise CliError(f"CSI を出力する機が {len(nodes)} 台あります（{found}）。"
                           "--port で 1 台を指定してください")
    if board is None:
        n = sum(b.role == role for b in boards)
        name = "送信機" if role == "tx" else "受信機"
        reason = "見つかりません" if n == 0 else f"{n} 台あります"
        raise CliError(f"{name}が{reason}（答えなかったポート: {', '.join(silent) or 'なし'}）。"
                       "uv run csikit doctor で確認してください")
    return board


def cmd_doctor(_: argparse.Namespace) -> int:
    """点検する."""
    checks = doctor.run()
    print(doctor.report(checks))
    return 1 if any(c.level is doctor.Level.NG for c in checks) else 0


def resolve_pair_ports(args: argparse.Namespace) -> tuple[str, str]:
    """書き込む先（送信機・受信機のポート）を決める.

    指定が無ければ WHO で探す。まだキットのファームが入っていない M5Stack Basic は答えないので、
    その場合は ``--tx-port`` と ``--rx-port`` を指定してもらう。
    """
    if args.tx_port and args.rx_port:
        if args.tx_port == args.rx_port:
            raise CliError("--tx-port と --rx-port が同じです")
        return args.tx_port, args.rx_port
    boards, _ = ports.find_boards(ports.list_ports())
    tx = args.tx_port or getattr(ports.pick_role(boards, "tx"), "port", None)
    rx = args.rx_port or getattr(ports.pick_role(boards, "rx"), "port", None)
    if tx is None or rx is None:
        found = ", ".join(f"{b.port}={b.role}" for b in boards) or "なし"
        raise CliError(
            f"送信機・受信機のポートを決められません（WHO に答えた M5Stack Basic: {found}）。\n"
            "  まだ書き込んでいない M5Stack Basic は WHO に答えません。1 台ずつつないで\n"
            "  uv run csikit doctor でポート名を確かめ、\n"
            "  --tx-port <T1 にするポート> --rx-port <R1 にするポート> を指定してください")
    if tx == rx:
        raise CliError(f"送信機と受信機が同じポート（{tx}）になりました。"
                       "--tx-port と --rx-port を指定してください")
    return tx, rx


def confirm(text: str, assume_yes: bool) -> bool:
    """確認を取る（--yes なら聞かない）."""
    if assume_yes:
        return True
    return input(f"{text} [y/N] ").strip().lower() in ("y", "yes")


def group_ports(args: argparse.Namespace) -> list[str]:
    """グループにする基板のポート（指定が無ければ、M5Stack に見えるポートすべて）.

    Raises:
        CliError: 台数が足りない・同じポートが 2 回ある。
    """
    found: list[str] = args.ports or [p.device for p in ports.list_ports() if p.chip is not None]
    if len(set(found)) != len(found):
        raise CliError("--ports に同じポートが 2 回あります")
    if not 1 <= len(found) <= group.MAX_NODES:
        raise CliError(f"グループは 1〜{group.MAX_NODES} 台です"
                       f"（今は {len(found)} 台: {', '.join(found) or 'なし'}）")
    return found


def is_grouped(board: ports.Board) -> bool:
    """グループに登録済みの csi-node か."""
    return board.role == "node" and bool(board.paired)


def ask_boards(targets: Sequence[str]) -> list[ports.Board]:
    """書き込む前に、答える基板だけを見分ける（まっさらな基板は答えない）."""
    found = []
    for port in targets:
        try:
            board = ports.identify(port)
        except OSError:
            continue  # 開けない理由は、書き込みのときに改めて示す
        if board is not None:
            found.append(board)
    return found


def previous_gid(args: argparse.Namespace, before: Sequence[ports.Board]) -> str | None:
    """書き込む前に、引き継ぐグループを決めて、控えがあることを確かめる（書き込むと登録は消える）.

    Raises:
        group.GroupError: 決められない・控えが無い・控えが古い。
    """
    if args.new_key:
        gid = None
    else:
        gid = args.gid or group.pick_gid([b.mac for b in before],
                                         {b.gid for b in before if is_grouped(b)})
    if gid is None:
        return None
    saved = group.need(gid)
    group.next_roster(saved, max((b.roster for b in before if b.gid == gid), default=0))
    return gid


def names(nodes: Sequence[int]) -> str:
    """機番号の並びの表示（N1・N2）."""
    return "・".join(f"N{n}" for n in nodes)


def dummy_nodes(gid: str) -> frozenset[int]:
    """グループの仮の相手の機番号（この PC に控えが無ければ、分からないので空）."""
    try:
        saved = group.load(gid)
    except group.GroupError:
        return frozenset()
    return saved.dummies if saved is not None else frozenset()


def set_clock(board: ports.Board) -> None:
    """登録の後の再起動で忘れた日時を、PC から教える（できなくても、登録は済んでいるので続ける）."""
    try:
        ok = mesh.teach_time(board).ok
    except (control.ControlError, OSError):
        ok = False
    if ok:
        print("PC の日時を教えました（電源を入れ直すと忘れます）")
    else:
        print("注意: 日時を教えられませんでした。液晶の時計が --:-- のままなら "
              f"uv run python scripts/sd_fetch.py --port {board.port} time", file=sys.stderr)


def tell_wifi(port: str) -> None:
    """書き込みで Wi-Fi の設定が消えたことと、入れ直し方を知らせる."""
    print("Wi-Fi の設定は、書き込みで消えています。起動のときに時刻を取るなら、入れ直してください: "
          f"uv run python scripts/sd_fetch.py --port {port} wifi --ssid <Wi-Fi の名前>")


def tell_dummy(plan: group.Group) -> None:
    """1 台だけのグループなら、仮の相手が付いていることを知らせる."""
    if plan.dummies:
        print(f"1 台だけなので、仮の相手 {names(sorted(plan.dummies))} を付けました"
              "（実在しない機。液晶には DUMMY と出る。"
              "uv run csikit mesh add で本物の機と入れ替わる）")


def without_dummies(nodes: str, dummies: frozenset[int]) -> str:
    """応答の機番号の並び（``2,3``。無ければ ``-``）から、仮の相手を除く."""
    return ",".join(n for n in nodes.split(",")
                    if not (n.isdecimal() and int(n) in dummies)) or "-"


def tell_roster(board: ports.Board, plan: group.Group) -> None:
    """新しい一覧が、電波で全機に伝わるのを待って知らせる."""
    print("新しい一覧を電波で配っています（受け取った機は 1 回再起動します）", flush=True)
    roster = plan.roster
    st = mesh.wait_roster(board, roster, plan.dummies)
    if st is None:
        print("様子を読めませんでした。uv run csikit mesh status で確かめてください",
              file=sys.stderr)
    elif st.recording:
        print("記録中なので、記録を止めた後に反映されます", file=sys.stderr)
    elif late := st.behind(roster, plan.dummies):
        print(f"注意: {names(late)} にはまだ伝わっていません。電源が入って電波が届けば、"
              "自動で追いつきます（csikit mesh status で確かめる）", file=sys.stderr)
    else:
        print(f"全 {len(plan.real)} 台が新しい一覧（版 {st.roster}）になりました")


def cmd_flash_group(args: argparse.Namespace) -> int:
    """全機に csi-node を書き込み、グループに登録する."""
    targets = group_ports(args)
    gid = previous_gid(args, ask_boards(targets))
    if gid is not None:
        print(f"グループ {gid} の番号・鍵・機番号を引き継ぎます（新しく作るなら --new-key）")
    elif len(targets) == 1:
        print("1 台だけの新しいグループを作ります。"
              "ほかの機も入れるなら、全部つないでからやり直すか、後から uv run csikit mesh add")
    if not args.pair_only:
        esptool = flash.find_esptool()
        image = flash.check_image(args.node_bin or flash.default_image("node"))
        print(f"書き込む .bin: {image}")
        print(f"書き込む先（{len(targets)} 台）: {', '.join(targets)}")
        print("書き込むと、基板の元の中身・組・Wi-Fi の設定は消えます。"
              "残すなら先に scripts/backup_flash.py で吸い出してください")
        if not confirm("書き込みますか", args.yes):
            print("やめました")
            return 1
        for port in targets:
            flash.write_image(port, image, esptool)
    boards = [pairing.wait_role(port, "node") for port in targets]
    plan = group.plan(boards, new_key=args.new_key, gid=gid)
    print(f"グループ {plan.gid} に {len(boards)} 台を登録しています（この {len(boards)} 台が"
          "再起動します）")
    done = group.register(boards, plan)
    for b in done:
        print(f"{doctor.board_name(b)}: {b.port}  mac={doctor.mac_text(b.mac)}  fw={b.fw}")
    print(f"登録しました。鍵の控え: {group.store_path(plan.gid)}"
          "（人に渡さない・リポジトリに入れない）")
    tell_dummy(plan)
    if away := [n for n, mac in plan.real.items() if mac not in {b.mac for b in boards}]:
        print(f"つないでいない {names(away)} は、一覧に残します"
              "（外すなら uv run csikit mesh remove <機番号>）")
        tell_roster(done[0], plan)
    set_clock(done[0])
    if not args.pair_only:
        tell_wifi(done[0].port)
    print("次は uv run csikit mesh status")
    return 0


def choose_group(gid: str | None, others: Sequence[ports.Board]) -> group.Group:
    """足す・外す先のグループを決める（指定 → つないだほかの機 → 控えが 1 つだけならそれ）.

    Raises:
        CliError: 決められない。
        group.GroupError: 控えが無い・別々のグループが混ざっている。
    """
    gids = {b.gid for b in others}
    if gid is None and gids:
        gid = group.pick_gid([], gids)
    if gid is not None:
        return group.need(gid)
    saved = group.saved()
    if len(saved) == 1:
        return saved[0]
    listed = "、".join(group.describe(g) for g in saved) or "なし"
    raise CliError("どのグループか決められません。グループの機を 1 台つなぐか、"
                   "--gid で指定してください"
                   f"（控え: {listed}）")


def newcomer(port: str | None, boards: Sequence[ports.Board], silent: Sequence[str]) -> str:
    """足す基板のポート（指定が無ければ、グループに入っていない 1 台）.

    Raises:
        CliError: 見つからない・2 台以上ある・もう登録済み。
    """
    joined = {b.port: b for b in boards if is_grouped(b)}
    if port is None:
        found = [b.port for b in boards if b.port not in joined] + list(silent)
        if len(found) != 1:
            raise CliError(f"足す基板を 1 台だけつなぐか、--port で指定してください（候補: "
                           f"{', '.join(found) or 'なし'}）")
        return found[0]
    if port in joined:
        b = joined[port]
        raise CliError(f"{port} は、もうグループ {b.gid} の N{b.node} です。"
                       "別のグループに移すなら、先にその機を外してください"
                       "（uv run csikit mesh remove・unpair）")
    return port


def ready_node(port: str, args: argparse.Namespace) -> ports.Board | None:
    """足す基板を csi-node にする（もう入っていれば書き込まない。やめたら None）."""
    found = ask_boards([port])
    if found and found[0].role == "node":
        return found[0]
    esptool = flash.find_esptool()
    image = flash.check_image(args.node_bin or flash.default_image("node"))
    print(f"{port} には csi-node が入っていないので、書き込みます: {image}")
    print("書き込むと、基板の元の中身・組・Wi-Fi の設定は消えます。"
          "残すなら先に scripts/backup_flash.py で吸い出してください")
    if not confirm("書き込みますか", args.yes):
        print("やめました")
        return None
    flash.write_image(port, image, esptool)
    return pairing.wait_role(port, "node")


def cmd_mesh_add(args: argparse.Namespace) -> int:
    """つないだ 1 台をグループに足す（``replace`` なら、その番号の機と交換する）."""
    usb = [p for p in ports.list_ports() if p.chip is not None or p.device == args.port]
    boards, silent = ports.find_boards(usb)
    port = newcomer(args.port, boards, list(silent))
    others = [b for b in boards if is_grouped(b) and b.port != port]
    previous = choose_group(args.gid, others)
    seen = max((b.roster for b in others if b.gid == previous.gid), default=0)
    replaced: int | None = getattr(args, "node", None)
    group.next_roster(previous, seen)  # 控えが古ければ、書き込む前に止める
    if replaced is not None and replaced not in previous.members:
        raise CliError(f"N{replaced} はグループ {previous.gid} にいません")
    board = ready_node(port, args)
    if board is None:
        return 1
    plan = group.with_member(previous, board, replaced, seen)
    done = group.register([board], plan)[0]
    print(f"グループ {plan.gid} に N{done.node}（{port}）を登録しました（全 {len(plan.real)} 台）")
    tell_dummy(plan)
    tell_roster(done, plan)
    set_clock(done)
    if replaced in previous.real and board.mac != previous.real[replaced]:
        print(f"前の N{replaced} は、電源が入って電波が届けば、自分で登録と鍵を消します。"
              "手元に無いなら、残りの全機をつないで "
              "uv run csikit flash --group --pair-only --new-key")
    return 0


def cmd_mesh_remove(args: argparse.Namespace) -> int:
    """1 台をグループから外す（つないだ 1 台を通して、電波で全機に伝える）."""
    boards, _ = ports.find_boards(ports.list_ports())
    joined = [b for b in boards if is_grouped(b)]
    if not joined:
        raise CliError("グループの機を 1 台つないでください（外す機でも、残る機でもよい）")
    previous = choose_group(args.gid, joined)
    inside = [b for b in joined if b.gid == previous.gid]
    if not inside:
        raise CliError(f"グループ {previous.gid} の機がつながっていません")
    seen = max(b.roster for b in inside)
    if args.node not in previous.real and seen < previous.roster:
        plan = previous  # 前に途中で止まった。控えの一覧をもう一度配る
    else:
        plan = group.without(previous, args.node, seen)
    carrier = min(inside, key=lambda b: (b.node == args.node, b.node))
    print(f"グループ {plan.gid} から N{args.node} を外します。外した機は、登録と鍵を自分で消します"
          "（後で mesh add で戻せます）")
    if not confirm("外しますか", args.yes):
        print("やめました")
        return 1
    before = mesh.status(carrier)
    heard = carrier.node == args.node or any(
        p.node == args.node and p.state == "ok" for p in before.peers)
    group.save(plan)
    reply = mesh.offer_roster(carrier, group.roster_command(plan))
    if not reply.ok and reply.reason != "not_newer":
        print(refused(reply), file=sys.stderr)
        return 1
    if before.recording:
        print("記録中なので、記録を止めた後に反映されます", file=sys.stderr)
    elif carrier.node == args.node:
        print("ほかの機に伝えてから、この機の登録を消しています", flush=True)
        gone = pairing.wait_cleared(carrier)
        print(f"N{args.node}（{gone.port}）を外しました")
    else:
        tell_roster(carrier, plan)
    if carrier.node != args.node:
        tell_dummy(plan)
    if not heard:
        print(f"注意: N{args.node} の電波が届いていないので、その機にはまだ鍵が残っています。"
              "電源が入って電波が届けば、自分で消します。手元に無いなら、残りの全機をつないで "
              "uv run csikit flash --group --pair-only --new-key", file=sys.stderr)
    return 0


def cmd_mesh_swap(args: argparse.Namespace) -> int:
    """2 台の機番号を入れ替える（全機を USB でつなぎ、登録し直す）."""
    boards, _ = ports.find_boards(ports.list_ports())
    previous = choose_group(args.gid, [b for b in boards if is_grouped(b)])
    inside = [b for b in boards if is_grouped(b) and b.gid == previous.gid]
    plan = group.swapped(previous, args.a, args.b, inside)
    if any(mesh.status(b).recording for b in inside):
        raise CliError("記録中は変えられません。先に uv run csikit mesh stop")
    print(f"グループ {plan.gid} の N{args.a} と N{args.b} を入れ替えます"
          f"（{len(inside)} 台とも再起動します。鍵とグループの番号は変わりません）")
    if not confirm("入れ替えますか", args.yes):
        print("やめました")
        return 1
    done = group.register(inside, plan)
    for b in done:
        print(f"{doctor.board_name(b)}: {b.port}")
    set_clock(done[0])
    print("入れ替えました。前の記録には、前の番号が残ります。"
          f"チャンネルは {control.HOME_CHANNEL} に戻りました")
    print("置いた場所を登録しているなら、番号が変わったので作り直してください"
          "（uv run csikit place new）")
    return 0


def setting_targets(args: argparse.Namespace) -> list[ports.Board]:
    """設定を変える機（``--port``・``--node``・``--all`` のどれか）を決める.

    Raises:
        CliError: 見つからない・2 つ以上のグループがつながっていて決められない。
    """
    boards, _ = ports.find_boards(ports.list_ports())
    joined = [b for b in boards if is_grouped(b)]
    if args.port is not None:
        found = [b for b in joined if b.port == args.port]
        if not found:
            raise CliError(f"{args.port} は、グループに登録した基板として答えません。"
                           "uv run csikit doctor で確認してください")
        return found
    if args.gid is not None:
        joined = [b for b in joined if b.gid == args.gid]
    gids = sorted({b.gid for b in joined})
    if len(gids) > 1:
        raise CliError(f"別々のグループの機がつながっています（{', '.join(gids)}）。"
                       "--gid か --port で指定してください")
    if args.node is not None:
        joined = [b for b in joined if b.node == args.node]
    if not joined:
        who = "グループの機" if args.node is None else f"N{args.node}"
        raise CliError(f"{who}が USB でつながっていません（この設定は電波では伝わりません）")
    return sorted(joined, key=lambda b: b.node)


def cmd_mesh_set(args: argparse.Namespace) -> int:
    """つないだ機の設定を変える（1 台ずつ順に。途中で断られても、残りの機に続ける）."""
    mesh.setting_command(args.item, args.value)  # 値がおかしければ、1 台にも送らない
    targets = setting_targets(args)
    setting = mesh.SETTINGS[args.item]
    failed = 0
    for board in targets:
        name = f"{doctor.board_name(board)}（{board.port}）"
        try:
            reply = mesh.apply(board, args.item, args.value)
        except (control.ControlError, OSError) as e:
            print(f"{name}: {e}", file=sys.stderr)
            failed += 1
            continue
        if not reply.ok:
            print(f"{name}: {refused(reply)}", file=sys.stderr)
            failed += 1
            continue
        auto = "（自動）" if reply.fields.get("auto") == "1" else ""
        value = f"{reply.fields.get(setting.reply)}{setting.unit}{auto}"
        print(f"{name}: {args.item} を {value} にしました")
    if failed < len(targets):
        print("再起動しても残ります" if setting.kept else "再起動すると既定に戻ります")
    if args.all and len(targets) < targets[0].nodes:
        print(f"注意: グループの {targets[0].nodes} 台のうち、"
              f"つないだ {len(targets)} 台だけに送りました", file=sys.stderr)
    return 1 if failed else 0


def cmd_flash(args: argparse.Namespace) -> int:
    """書き込んで組ませる."""
    if args.group:
        return cmd_flash_group(args)
    if args.ports or args.node_bin or args.new_key or args.gid:
        raise CliError("--ports・--node-bin・--new-key・--gid は --group と一緒に使います")
    tx_port, rx_port = resolve_pair_ports(args)
    if not args.pair_only:
        esptool = flash.find_esptool()
        images = {"tx": flash.check_image(args.tx_bin or flash.default_image("tx")),
                  "rx": flash.check_image(args.rx_bin or flash.default_image("rx"))}
        print(f"送信機（T1）: {tx_port} ← {images['tx']}")
        print(f"受信機（R1）: {rx_port} ← {images['rx']}")
        print("書き込むと、M5Stack Basic の元の中身（買ったときのデモなど）は消えます。"
              "残すなら先に scripts/backup_flash.py で吸い出してください")
        if not confirm("書き込みますか", args.yes):
            print("やめました")
            return 1
        flash.write_image(tx_port, images["tx"], esptool)
        flash.write_image(rx_port, images["rx"], esptool)
    tx = pairing.wait_role(tx_port, "tx")
    rx = pairing.wait_role(rx_port, "rx")
    print("組ませています（両方が再起動します。受信機は最大 40 秒ほどかかります）")
    result = pairing.pair(tx, rx)
    for name, board in (("送信機（T1）", result.tx), ("受信機（R1）", result.rx)):
        print(f"{name}: {board.port}  mac={doctor.mac_text(board.mac)}  fw={board.fw}")
    set_clock(result.rx)
    if not args.pair_only:
        tell_wifi(result.rx.port)
    print("組ませました。次は uv run csikit monitor")
    return 0


# 断られたときの理由 → 直し方（受信機の CH・TXPS の reason=）
REASON_HINTS = {
    "tx_no_ack": "送信機から了解が来ません。2 台とも元のチャンネルのままです。"
                 "送信機の電源・距離と、組（uv run csikit doctor）を確かめてください",
    "tx_nack": "送信機が断りました（範囲外など）。2 台とも元のままです",
    "lost_link": "新しい出力で送信機の電波が届かなかったので、送信機は元の出力に戻りました",
    "out_of_range": "値が受け付ける範囲の外です",
    "no_key": "組が未設定です。uv run csikit flash --pair-only で組ませてください"
              "（グループなら --group も付ける）",
    "no_ack": "了解しない機があるので、全機とも元のチャンネルのままです。"
              "その機の電源・距離を確かめてください",
    "lost_nodes": "切り替えた後、合図の届かない機があります。"
                  "見失った機は、仲間を探して後から追いつきます（最大 2 分ほど）。"
                  "uv run csikit mesh status で確かめてください",
    "already_recording": "もう記録中です。止めるのは uv run csikit mesh stop",
    "not_recording": "記録していません。始めるのは uv run csikit mesh start",
    "recording": "記録中は変えられません。先に uv run csikit mesh stop",
    "joining": "起動した直後で、仲間の合図を待っています。数秒おいてもう一度",
}


def refused(reply: control.Reply) -> str:
    """断られたときの文."""
    hint = REASON_HINTS.get(reply.reason, "")
    missing = reply.fields.get("missing")
    who = f"・足りない機番号 {missing}" if missing else ""
    return f"断られました（reason={reply.reason}{who}）。{hint}"


def receiver(port: str | None) -> ports.Board:
    """受信機を見分ける（ポートの指定が無ければ探す）.

    Raises:
        CliError: 指定のポートが受信機として答えない・見つからない。
    """
    if port is None:
        return find_role("rx")
    board = ports.identify(port)
    if board is None or board.role != "rx":
        raise CliError(f"{port} は受信機として答えません。uv run csikit doctor で確認してください")
    return board


def grouped_node(port: str | None) -> ports.Board | None:
    """グループに登録済みの csi-node（ポートの指定が無ければ、最初に見つかった 1 台）."""
    if port is not None:
        found = [b] if (b := ports.identify(port)) is not None else []
    else:
        found, _ = ports.find_boards(ports.list_ports())
    return next((b for b in found if b.role == "node" and b.paired), None)


ROSTER_NOTES = {"old": "  一覧が古い（自動で追いつく）",
                "new": "  一覧が新しい（この機が追いつく）",
                "differs": "  一覧が食い違う"}
SD_NAMES = {"no_card": "カードなし", "ready": "待機", "recording": "記録中",
            "error": "書けない（立て直し中）"}


def need_grouped_node(port: str | None) -> ports.Board:
    """グループに登録済みの csi-node を 1 台選ぶ.

    Raises:
        CliError: 見つからない。
    """
    board = grouped_node(port)
    if board is None:
        raise CliError("グループに登録した基板が見つかりません。"
                       "uv run csikit doctor で確認してください")
    return board


def cmd_mesh_start(args: argparse.Namespace) -> int:
    """全機の SD の記録を始める."""
    board = need_grouped_node(args.port)
    dummies = dummy_nodes(board.gid)
    reply = mesh.start(board)
    if not reply.ok:
        print(refused(reply), file=sys.stderr)
        return 1
    f = reply.fields
    print(f"記録を始めました（sid {f.get('sid')}。SD に記録中の機番号: {f.get('recording')}）")
    problems = [(f.get("no_card", "-"), "SD カードが無いので、記録しない機番号"),
                (f.get("error", "-"), "SD に書けない機番号"),
                (without_dummies(f.get("missing", "-"), dummies),
                 "開始を受け取った返事が無い機番号（届けば後から始めます）")]
    for nodes, text in problems:
        if nodes != "-":
            print(f"注意: {text}: {nodes}", file=sys.stderr)
    return 0 if f.get("recording", "-") != "-" else 1


def cmd_mesh_stop(args: argparse.Namespace) -> int:
    """全機の SD の記録を止める."""
    board = need_grouped_node(args.port)
    reply = mesh.stop(board)
    if not reply.ok:
        print(refused(reply), file=sys.stderr)
        return 1
    print(f"記録を止めました（sid {reply.fields.get('sid')}。約 3 秒後にファイルが閉じます）")
    missing = without_dummies(reply.fields.get("missing", "-"), dummy_nodes(board.gid))
    if missing != "-":
        print(f"注意: 停止を受け取った返事が無い機番号: {missing}"
              "（電波が届く所に戻れば止まります）", file=sys.stderr)
    return 0


def cmd_mesh_mark(args: argparse.Namespace) -> int:
    """全機の記録に印を付ける."""
    board = need_grouped_node(args.port)
    reply = mesh.mark(board, args.label)
    if not reply.ok:
        print(refused(reply), file=sys.stderr)
        return 1
    print(f"印 {args.label} を付けました（番号 {reply.fields.get('ev')}・"
          f"届いた機番号 {reply.fields.get('ok')}）")
    missing = without_dummies(reply.fields.get("missing", "-"), dummy_nodes(board.gid))
    if missing != "-":
        print(f"注意: 印が届かなかった機番号: {missing}", file=sys.stderr)
    return 0


def read_all(paths: Sequence[Path]) -> Iterator[str]:
    """記録の行を、ファイルの順につなげて返す."""
    for path in paths:
        with io.open_rx_text(path) as f:
            yield from f


def cmd_mesh_check(args: argparse.Namespace) -> int:
    """取り込んだ記録の、無い行の理由を数える."""
    failed = 0
    sessions: dict[tuple[str, ...], list[Path]] = {}
    for path in sorted(args.csv, key=lambda p: p.name):  # 名前の順 = 記録の順
        try:
            sessions.setdefault(reception.session_key(path), []).append(path)
        except (OSError, ValueError) as e:
            print(f"{path.name}: 読めません: {e}", file=sys.stderr)
            failed += 1
    for paths in sessions.values():
        name = paths[0].name + (f" ほか {len(paths) - 1} 個" if len(paths) > 1 else "")
        try:
            result = reception.audit(read_all(paths))
        except (OSError, ValueError, KeyError) as e:
            print(f"{name}: 照合できません: {e}", file=sys.stderr)
            failed += 1
            continue
        print(name)
        for p in result.paths:
            restarts = f"・送信機の再起動 {p.boots - 1} 回" if p.boots > 1 else ""
            print(f"  N{p.tx} から: 行 {p.stored}/{p.sent}  受けた印が無い {p.missed}"
                  f"（{p.missed / p.sent:.1%}）  省いた {p.skipped}  失った {p.lost}"
                  f"{f'  記録が途切れた間 {p.gap}' if p.gap else ''}{restarts}")
        print(f"  説明のつかない差: {result.unexplained}")
        failed += result.unexplained > 0
    return 1 if failed else 0


def cmd_merge(args: argparse.Namespace) -> int:
    """同じ記録の全機のファイルを、時計を合わせて 1 つの表にまとめ、帳簿を照合する."""
    if not args.dir.is_dir():
        raise CliError(f"記録のフォルダがありません: {args.dir}")
    found = merge.find(args.dir)
    if args.sid is None:
        if not found:
            raise CliError(f"グループの記録がありません: {args.dir}")
        print("まとめられる記録（uv run csikit merge <sid>）")
        for sid, nodes in found.items():
            names = "・".join(f"N{n}" for n in merge.choose(nodes))
            print(f"  {sid}  {names}  {min(p.name for ps in nodes.values() for p in ps)}")
        return 0
    if args.sid not in found:
        raise CliError(f"sid {args.sid} の記録がありません: {args.dir}"
                       "（番号の一覧は uv run csikit merge）")
    try:
        result = merge.merge(merge.choose(found[args.sid]), args.sid)
        merge.place(result, layout.load_all(args.layouts),
                    lambda sid: sessions.read_layout(args.meta_dir, sid), args.out)
    except (merge.MergeError, ValueError) as e:
        raise CliError(str(e)) from e
    text = list(merge.report(result))
    print("\n".join(text))
    out = args.out / f"{args.sid}.merged.parquet"
    rows = merge.save(result, out)
    out.with_suffix(".txt").write_text("\n".join(text) + "\n", encoding="utf-8")
    print(f"書いた: {out}（{rows} 行）と、この報告 {out.with_suffix('.txt').name}")
    return 1 if result.unexplained else 0


def _power_text(dbm: float | None) -> str:
    """送信出力の表示（分からなければ空）."""
    return "" if dbm is None else f"  出力 {dbm:.1f} dBm"


def cmd_mesh_status(args: argparse.Namespace) -> int:
    """グループの全機が電波で見えるかを出す."""
    board = need_grouped_node(args.port)
    st = mesh.status(board)
    dummies = dummy_nodes(board.gid)
    peers = [p for p in st.peers if p.node not in dummies]
    print(f"N{st.node}（{board.port}）から見たグループ {board.gid}: "
          f"{sum(p.state == 'ok' for p in peers) + 1}/{st.nodes - len(dummies)} 台・ch{st.channel}"
          f"・{f'記録中（sid {st.sid}）' if st.recording else '記録していない'}")
    print(f"  N{st.node}: この機  SD {SD_NAMES.get(st.sd, st.sd)}{_power_text(st.tx_power_dbm)}"
          f"  日時 {st.now}  一覧の版 {st.roster}"
          f"{f'（止まったら版 {st.roster_next}）' if st.roster_next else ''}")
    states = {"ok": "見える", "lost": "見失った", "never": "まだ見えない"}
    for p in peers:
        detail = ("" if p.state == "never" else
                  f"  RSSI {p.rssi_dbm} dBm  欠け {p.loss_ratio:.1%}  合図 {p.heard_ms} ms 前"
                  f"  SD {SD_NAMES.get(p.sd, p.sd)}{_power_text(p.tx_power_dbm)}"
                  f"{ROSTER_NOTES.get(p.listing, '')}")
        print(f"  N{p.node}: {states.get(p.state, p.state)}{detail}")
    if dummies:
        print(f"  {names(sorted(dummies))}: 仮の相手（実在しない機。1 台だけのグループに付く。"
              "uv run csikit mesh add で本物の機と入れ替わる）")
    if any(p.listing == "differs" for p in peers):
        print("一覧の中身が食い違う機があります。つないで uv run csikit flash --group --pair-only",
              file=sys.stderr)
        return 1
    if any(p.state != "ok" for p in peers) or len(peers) + len(dummies) != st.nodes - 1:
        print("見えない機は、電源・距離・登録（csikit doctor）を確かめてください", file=sys.stderr)
        return 1
    return 0


def cmd_mesh_role(args: argparse.Namespace) -> int:
    """1 台の役割（送受・送信だけ・受信だけ）を決める."""
    board = ports.identify(args.port)
    if board is None:
        raise CliError(f"{args.port} が WHO に答えません。uv run csikit doctor で確認してください")
    reply = mesh.set_duty(board, args.duty)
    if not reply.ok:
        print(refused(reply), file=sys.stderr)
        return 1
    print(f"{doctor.board_name(board)}（{args.port}）を {reply.fields.get('do')} にしました"
          "（再起動しても残ります）")
    return 0


def cmd_channel(args: argparse.Namespace) -> int:
    """2 台（グループなら全機）のチャンネルを変える."""
    rx = grouped_node(args.port) or receiver(args.port)
    if rx.role == "node" and dummy_nodes(rx.gid):
        raise CliError("1 台だけのグループでは、チャンネルを変えられません"
                       "（仮の相手が了解しないため）。"
                       "先に uv run csikit mesh add で機を足してください")
    reply = control.set_channel(rx, args.channel)
    if not reply.ok:
        print(refused(reply), file=sys.stderr)
        return 1
    agreed = f"全 {rx.nodes} 台が了解" if rx.role == "node" else "送信機も了解"
    print(f"チャンネルを {reply.fields.get('channel')} にしました（{agreed}。"
          f"送り直し {int(reply.fields.get('attempts', '1')) - 1} 回）")
    if rx.role == "node":
        print("全機が揃ったので、再起動してもこのチャンネルから始めます")
    else:
        print(f"M5Stack Basic を再起動すると ch{control.HOME_CHANNEL} に戻ります")
    return 0


def has_receiver() -> bool:
    """2 台用の受信機がつながっているか."""
    return ports.pick_role(ports.find_boards(ports.list_ports())[0], "rx") is not None


def cmd_txpower(args: argparse.Namespace) -> int:
    """送信機の出力を変える."""
    if grouped_node(args.port) is not None and (
            args.port is not None or not has_receiver()):
        raise CliError("txpower は 2 台用です。グループの機は "
                       "uv run csikit mesh set txpower <dBm> --node N2（全機なら --all）")
    rx = receiver(args.port)
    reply = control.set_tx_power(rx, args.dbm)
    if not reply.ok:
        print(refused(reply), file=sys.stderr)
        return 1
    print(f"送信機の出力を {reply.fields.get('dbm')} dBm にしました（指定 {args.dbm:g} dBm。"
          "出力は段階に丸められます）")
    print("記録の途中では変えないでください。既定の出力に戻すには、送信機を再起動します")
    return 0


def cmd_unpair(args: argparse.Namespace) -> int:
    """つながっている M5Stack Basic の組を消す（``--port`` ならその 1 台だけ）."""
    if args.port is not None:
        boards = [b] if (b := ports.identify(args.port)) is not None else []
    else:
        boards, _ = ports.find_boards(ports.list_ports())
    if not boards:
        raise CliError("WHO に答える M5Stack Basic が見つかりません。"
                       "uv run csikit doctor で確認してください")
    for b in boards:
        print(f"{doctor.board_name(b)}: {b.port}  mac={doctor.mac_text(b.mac)}")
    print("組・グループの登録（相手の MAC と鍵）と、Wi-Fi の設定を消します。"
          "消した後は、無線の命令を受け付けません")
    if not confirm("消しますか", args.yes):
        print("やめました")
        return 1
    failed = 0
    for b in boards:
        try:  # 組を消すと再起動するので、先に消す
            wifi = control.clear_wifi(b)
        except control.ControlError:
            wifi = control.Reply(ok=False, fields={})
        if wifi is not None and not wifi.ok:
            print(f"{b.port}: Wi-Fi の設定を消せませんでした。設定してあるなら "
                  f"uv run python scripts/sd_fetch.py --port {b.port} wifi --clear",
                  file=sys.stderr)
            failed += 1
        reply = control.unpair(b)
        if reply.ok:
            print(f"{b.port}: 消しました（再起動します）")
        else:
            failed += 1
            print(f"{b.port}: 消せませんでした（reason={reply.reason}。ファームが古いと"
                  "この命令を知りません）", file=sys.stderr)
    if any(b.role == "node" for b in boards):
        print("グループに戻すには uv run csikit mesh add（全機なら uv run csikit flash --group "
              "--pair-only）")
    else:
        print("組ませ直すには uv run csikit flash --pair-only")
    return 1 if failed else 0


def run_script(name: str, argv: list[str]) -> int:
    """scripts/ のスクリプトの main を呼ぶ.

    Raises:
        CliError: scripts/ が無い（リポジトリを clone せずに入れた場合）。
    """
    if not (SCRIPTS_DIR / f"{name}.py").is_file():
        raise CliError(f"{SCRIPTS_DIR / name}.py がありません。リポジトリを clone して、"
                       "その中で uv run csikit を使ってください")
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    module = importlib.import_module(name)
    code: int = module.main(argv)
    return code


def rx_port(args: argparse.Namespace) -> str:
    """受信機のポート（指定が無ければ探す）."""
    port: str = args.port or find_role("rx").port
    print(f"受信機（R1）: {port}", file=sys.stderr)
    return port


def cmd_monitor(args: argparse.Namespace) -> int:
    """受信のモニタ."""
    from csikit import monitor

    try:
        return monitor.run(rx_port(args), args.duration, args.save_figure)
    except monitor.MonitorError as e:
        raise CliError(str(e)) from e


def record_targets(args: argparse.Namespace) -> tuple[str, str | None, bool]:
    """記録する受信機のポートと、見つかれば送信機のファームの版、グループの機（csi-node）か.

    ポートの指定が無ければ 1 回探して両方を見る。送信機が PC につながっていない・
    ポートを指定したときは、送信機の版は None（下書きでは ``unknown`` のまま）。
    """
    if args.port:
        try:
            board = ports.identify(args.port)
        except OSError:
            board = None  # 開けない理由は、記録のスクリプトが改めて示す
        name = doctor.board_name(board) if board is not None else "受信機（R1）"
        print(f"{name}: {args.port}", file=sys.stderr)
        return args.port, None, board is not None and board.role == "node" and bool(board.paired)
    boards, silent = ports.find_boards(ports.list_ports())
    rx = require_role(boards, silent, "rx")
    print(f"{doctor.board_name(rx)}: {rx.port}", file=sys.stderr)
    if rx.role == "node":
        return rx.port, None, bool(rx.paired)
    tx = ports.pick_role(boards, "tx")
    if tx is None or tx.fw == meta.UNKNOWN:
        print("送信機の版は分かりません（PC につながっていない）。下書きでは unknown になります",
              file=sys.stderr)
        return rx.port, None, False
    print(f"送信機（T1）: {tx.port}  fw={tx.fw}（メタデータの下書きに入れます）", file=sys.stderr)
    return rx.port, tx.fw, False


def cmd_record(args: argparse.Namespace) -> int:
    """記録（既定はリセットしない）."""
    port, tx_fw, is_node = record_targets(args)
    extra = ["--duration", str(args.duration), "--label", args.label, "--port", port]
    if tx_fw is not None:
        extra += ["--tx-fw", tx_fw]
    if not args.reset:
        extra.append("--no-reset")
    if is_node:
        extra.append("--mesh")
        if args.no_sd:
            extra.append("--no-sd")
    return run_script("capture_csi", [*extra, *args.rest])


def build_parser() -> argparse.ArgumentParser:
    """引数の定義."""
    parser = argparse.ArgumentParser(prog="csikit", description="M5Stack Basic 2 台の CSI キット")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("doctor", help="点検する（足りないもの・直し方を表示）")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("flash", help="2 台に書き込み、組ませる")
    p.add_argument("--tx-port", help="送信機（T1）にするポート（既定: WHO で探す）")
    p.add_argument("--rx-port", help="受信機（R1）にするポート（既定: WHO で探す）")
    p.add_argument("--tx-bin", type=Path,
                   help=f"送信機の .bin（既定: {flash.default_image('tx')}）")
    p.add_argument("--rx-bin", type=Path,
                   help=f"受信機の .bin（既定: {flash.default_image('rx')}）")
    p.add_argument("--pair-only", action="store_true", help="書き込まずに組ませ直す")
    p.add_argument("--group", action="store_true",
                   help="送受を兼ねる csi-node を全機に書き、グループに登録する（3 台以上）")
    p.add_argument("--ports", nargs="+", metavar="PORT",
                   help="--group の対象（既定: M5Stack に見えるポートすべて。機番号はこの順）")
    p.add_argument("--node-bin", type=Path,
                   help=f"--group の .bin（既定: {flash.default_image('node')}）")
    p.add_argument("--new-key", action="store_true",
                   help="--group で、番号と鍵を新しく作る（1 台失くした・控えが無いとき）")
    p.add_argument("--gid", help="--group で、引き継ぐグループの番号（既定: 基板と控えから決める）")
    p.add_argument("--yes", action="store_true", help="書き込みの確認を聞かない")
    p.set_defaults(func=cmd_flash)

    p = sub.add_parser("monitor", help="受信のモニタ（振幅のヒートマップ・レート・欠け・RSSI）")
    p.add_argument("--port", help="受信機のポート（既定: WHO で探す）")
    p.add_argument("--duration", type=float, help="自動で閉じるまでの時間 [sec]")
    p.add_argument("--save-figure", help="閉じるときの画面を保存する（例: monitor.png）")
    p.set_defaults(func=cmd_monitor)

    p = sub.add_parser("record", help="記録（scripts/capture_csi.py）")
    p.add_argument("--port", help="受信機のポート（既定: WHO で探す）")
    p.add_argument("--duration", type=float, required=True, help="記録時間 [sec]")
    p.add_argument("--label", required=True, help="条件の名前（例: empty・wave）")
    p.add_argument("--reset", action="store_true",
                   help="記録の初めに受信機をリセットする（起動時の表示も記録に残る。"
                        "SD に記録中は使わない）")
    p.add_argument("--no-sd", action="store_true",
                   help="グループの機でも、全機の SD の記録を始めない（USB だけに記録する）")
    p.set_defaults(func=cmd_record, passthrough=True)  # 知らない引数はスクリプトにそのまま渡す

    p = sub.add_parser(
        "channel", help="2 台（グループなら全機）のチャンネルを変える（無線で伝える）")
    p.add_argument("channel", type=int,
                   help=f"チャンネル（{control.CHANNEL_MIN}〜{control.CHANNEL_MAX}。"
                        f"2 台用は再起動で {control.HOME_CHANNEL} に戻り、グループは残る）")
    p.add_argument("--port", help="受信機か、グループの 1 台のポート（既定: WHO で探す）")
    p.set_defaults(func=cmd_channel)

    p = sub.add_parser(
        "txpower", help="2 台用: 送信機の出力を変える（グループは mesh set txpower）")
    p.add_argument("dbm", type=float,
                   help=f"出力 [dBm]（{control.TX_POWER_MIN_DBM:g}〜{control.TX_POWER_MAX_DBM:g}）")
    p.add_argument("--port", help="受信機のポート（既定: WHO で探す）")
    p.set_defaults(func=cmd_txpower)

    p = sub.add_parser("mesh", help="グループ（csi-node）の様子・記録の開始と停止・印・役割")
    mesh_sub = p.add_subparsers(dest="mesh_command", required=True)
    m = mesh_sub.add_parser("status", help="グループの全機が電波で見えるか")
    m.add_argument("--port", help="つないだ 1 台のポート（既定: WHO で探す）")
    m.set_defaults(func=cmd_mesh_status)
    for name, text in (("add", "つないだ 1 台をグループに足す（ほかの機には電波で伝わる）"),
                       ("replace", "つないだ 1 台を、その番号の機と交換する")):
        m = mesh_sub.add_parser(name, help=text)
        if name == "replace":
            m.add_argument("node", type=place.node_number, help="交換する機番号（例: N2）")
        m.add_argument("--port", help="足す基板のポート（既定: グループに入っていない 1 台）")
        m.add_argument("--gid", help="グループの番号（既定: つないだほかの機か、控えから決める）")
        m.add_argument("--node-bin", type=Path,
                       help="csi-node でなければ書き込む .bin"
                            f"（既定: {flash.default_image('node')}）")
        m.add_argument("--yes", action="store_true", help="書き込みの確認を聞かない")
        m.set_defaults(func=cmd_mesh_add)
    m = mesh_sub.add_parser("remove", help="1 台をグループから外す（その機の登録と鍵も消える）")
    m.add_argument("node", type=place.node_number, help="外す機番号（例: N3）")
    m.add_argument("--gid", help="グループの番号（既定: つないだ機から決める）")
    m.add_argument("--yes", action="store_true", help="確認を聞かない")
    m.set_defaults(func=cmd_mesh_remove)
    m = mesh_sub.add_parser("swap", help="2 台の機番号を入れ替える（グループの全機をつなぐ）")
    m.add_argument("a", type=place.node_number, help="入れ替える機番号（例: N1）")
    m.add_argument("b", type=place.node_number, help="もう 1 台の機番号（例: N3）")
    m.add_argument("--gid", help="グループの番号（既定: つないだ機から決める）")
    m.add_argument("--yes", action="store_true", help="確認を聞かない")
    m.set_defaults(func=cmd_mesh_swap)
    m = mesh_sub.add_parser(
        "set", help="つないだ機の設定を変える（出力・役割・省く段・SD の形式・切り替えの間隔）",
        epilog="値: " + " / ".join(f"{k} {v.values}" for k, v in mesh.SETTINGS.items()))
    m.add_argument("item", choices=list(mesh.SETTINGS), help="変える設定")
    m.add_argument("value", help="新しい値")
    which = m.add_mutually_exclusive_group(required=True)
    which.add_argument("--node", type=place.node_number, help="この機番号の 1 台（例: N2）")
    which.add_argument("--port", help="このポートの 1 台")
    which.add_argument("--all", action="store_true", help="つないだグループの全機")
    m.add_argument("--gid", help="グループの番号（別々のグループをつないでいるとき）")
    m.set_defaults(func=cmd_mesh_set)
    m = mesh_sub.add_parser("start", help="全機の SD の記録を始める")
    m.add_argument("--port", help="つないだ 1 台のポート（既定: WHO で探す）")
    m.set_defaults(func=cmd_mesh_start)
    m = mesh_sub.add_parser("stop", help="全機の SD の記録を止める")
    m.add_argument("--port", help="つないだ 1 台のポート（既定: WHO で探す）")
    m.set_defaults(func=cmd_mesh_stop)
    m = mesh_sub.add_parser("mark", help="全機の記録に印を付ける")
    m.add_argument("label", nargs="?", default=mesh.DEFAULT_LABEL,
                   help="印の名前（英数字・_・- で 24 文字まで）")
    m.add_argument("--port", help="つないだ 1 台のポート（既定: WHO で探す）")
    m.set_defaults(func=cmd_mesh_mark)
    m = mesh_sub.add_parser("check", help="取り込んだ記録の、無い行の理由を数える")
    m.add_argument("csv", nargs="+", type=Path, help="記録（.csv か .csv.zst）")
    m.set_defaults(func=cmd_mesh_check)
    m = mesh_sub.add_parser("role",
                            help="1 台の役割を決める（both 送受・tx 送信だけ・rx 受信だけ）")
    m.add_argument("duty", choices=mesh.DUTIES)
    m.add_argument("--port", required=True, help="役割を変える 1 台のポート")
    m.set_defaults(func=cmd_mesh_role)

    p = sub.add_parser("merge", help="同じ記録の全機のファイルを 1 つの表にまとめ、照合する")
    p.add_argument("sid", nargs="?", help="記録の番号（ファイル名の 8 桁。省くと一覧を出す）")
    p.add_argument("--dir", type=Path, default=Path("data/raw"),
                   help="取り込んだ記録のフォルダ（既定: %(default)s）")
    p.add_argument("--out", type=Path, default=Path("data/processed"),
                   help="表と報告の書き出し先（既定: %(default)s）")
    p.add_argument("--layouts", type=Path, default=layout.DEFAULT_DIR,
                   help="配置の置き場（既定: %(default)s）")
    p.add_argument("--meta-dir", type=Path, default=place.META_DIR,
                   help="メタデータの置き場（既定: %(default)s）")
    p.set_defaults(func=cmd_merge)

    place.add_parser(sub)

    p = sub.add_parser(
        "unpair",
        help="つながっている M5Stack Basic の組（相手の MAC と鍵）と Wi-Fi の設定を消す")
    p.add_argument("--port", help="この 1 台だけ消す（既定: つないだ全機）")
    p.add_argument("--yes", action="store_true", help="確認を聞かない")
    p.set_defaults(func=cmd_unpair)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """入口."""
    parser = build_parser()
    args, rest = parser.parse_known_args(argv)
    if rest and not getattr(args, "passthrough", False):
        parser.error(f"知らない引数: {' '.join(rest)}")
    args.rest = rest
    try:
        code: int = args.func(args)
    except (CliError, control.ControlError, pairing.PairError, group.GroupError,
            layout.LayoutError, flash.FlashError, FileNotFoundError, OSError) as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1
    return code


if __name__ == "__main__":
    sys.exit(main())
