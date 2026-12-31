"""テスト用の偽の M5Stack Basic（ファームの WHO・PAIRSET・CH・TXPS・PAIRCLEAR の応答をまねる）."""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

TX_BAUD = 115200  # [bit/s]
RX_BAUD = 921600  # [bit/s]
ZERO_MAC = "0" * 12
_PAIRSET = re.compile(r"^PAIRSET (\S+) (\S+)$")
_HEX12 = re.compile(r"^[0-9a-fA-F]{12}$")
_HEX32 = re.compile(r"^[0-9a-fA-F]{32}$")
_TIME = re.compile(r"^TIME (\d+) (-?\d+)$")
_CH = re.compile(r"^CH (\d+)$")
_TXPS = re.compile(r"^TXPS (\S+)$")
_GROUPSET = re.compile(r"^GROUPSET ([0-9a-f]{4}) (\d+) (\d+) (\S+) (\d+) ([0-9a-f]{32})$")
_ROSTER = re.compile(r"^ROSTER (\d+) (\S+)$")
TX_POWER_STEP_DBM = 0.25  # 送信出力の段 [dBm]（実物は指定より低い段に丸める）
BOOT_NOISE = b"\xff"  # 起動の後に受け口に残る化けた 1 文字（2026-10-29 の実機: # err cmd=?WHO）


@dataclass
class FakeDevice:
    """偽の M5Stack Basic 1 台（組は PAIRSET の直後に効く＝再起動を済ませたことにする）."""

    role: str
    mac: str
    peer: str = ZERO_MAC
    key: str | None = None
    fw: str = "1027-abcdef0"
    has_pair_command: bool = True  # False = 組の命令が無い古いファーム
    refuse_pairset: str | None = None  # 断る理由（None なら受け付ける）
    answers_who: bool = True
    channel: int = 11
    tx_power_dbm: float = 19.5  # 受信機なら「送信機の出力」として扱う
    relay_fails: str | None = None  # CH・TXPS で送信機に届かないときの理由（例: tx_no_ack）
    # 起動の途中の回数（その間に届いた命令は消える。読まれると起動の行を出し、
    # 受け口に化けた 1 文字を残す）
    boots: int = 0
    wifi: bool = False  # 時刻の取得に使う Wi-Fi の設定があるか
    received: list[str] = field(default_factory=list)
    # role="node"（csi-node）だけが使う
    gid: str = "0000"
    node: int = 0
    members: dict[int, str] = field(default_factory=dict)
    boot: int = 0
    duty: str = "both"
    missing_nodes: str = "-"  # 電波で見えない機番号（MSTAT・CH の missing=）
    recording: bool = False
    no_card: str = "-"  # SD カードの無い機番号
    roster: int = 0  # 一覧の版
    air: list[FakeDevice] = field(default_factory=list, repr=False)  # 電波の届く範囲の機（自分も）
    settings: dict[str, str] = field(default_factory=dict)  # STEP・SDFMT・SDROTATE で入れた値
    off: bool = False  # 電源が切れている（電波が届かない）

    @property
    def baud(self) -> int:
        """この M5Stack Basic のボーレート [bit/s]."""
        return TX_BAUD if self.role == "tx" else RX_BAUD

    @property
    def paired(self) -> bool:
        """組が設定済みか（node ならグループに登録済みか）."""
        if self.role == "node":
            return self.key is not None and self.node > 0
        return self.key is not None and self.peer != ZERO_MAC

    def who(self) -> str:
        """WHO の応答の行."""
        auth = "on" if self.paired else "off_no_key"
        if self.role == "node":
            return (f"# who role=node mac={self.mac} channel={self.channel} format=4 "
                    f"tx_mac={self.peer} auth={auth} tx_power_dbm=19.50 fw={self.fw} "
                    f"paired={int(self.paired)} gid={self.gid} node={self.node} "
                    f"nodes={len(self.members)} roster={self.roster} "
                    f"boot={self.boot} boots=1 do={self.duty} reason=-")
        if self.role == "tx":
            line = (f"[tx] who role=tx mac={self.mac} channel=11 auth={auth} "
                    f"tx_power_dbm=19.50 fw={self.fw}")
            return line + (f" paired={int(self.paired)} rx_mac={self.peer}"
                           if self.has_pair_command else "")
        line = (f"# who role=rx mac={self.mac} channel=11 format=3 tx_mac={self.peer} relay=1 "
                f"pico=0 auth={auth} tx_power_dbm=19.50 fw={self.fw}")
        return line + (f" paired={int(self.paired)}" if self.has_pair_command else "")

    def boot_line(self) -> str:
        """起動の行（実物の先頭の部分だけ）."""
        if self.role == "tx":
            return "[tx] CSI transmitter v4 commands=CH,WHO,TXP,WDTTEST,REBOOT,PAIRSET,PAIRCLEAR"
        return "# CSI receiver format=3"

    def handle(self, line: str) -> list[str]:
        """1 行の命令に応答する."""
        self.received.append(line)
        prefix = "[tx]" if self.role == "tx" else "#"
        if line == "":
            return []
        if line == "WHO":
            return [self.who()] if self.answers_who else []
        if self.role == "node":
            return self.handle_node(line)
        m = _PAIRSET.match(line)
        if m and self.has_pair_command:
            if self.refuse_pairset:
                return [f"{prefix} err cmd=PAIRSET reason={self.refuse_pairset}"]
            mac, key = m.groups()
            if not _HEX12.match(mac) or mac == ZERO_MAC:
                return [f"{prefix} err cmd=PAIRSET reason=bad_mac"]
            if not _HEX32.match(key):
                return [f"{prefix} err cmd=PAIRSET reason=bad_key"]
            self.peer, self.key = mac.lower(), key.lower()
            return [f"{prefix} ack cmd=PAIRSET restarting"]
        if line == "PAIRCLEAR" and self.has_pair_command:
            self.peer, self.key = ZERO_MAC, None
            return [f"{prefix} ack cmd=PAIRCLEAR restarting"]
        if self.role == "rx" and line == "WIFICLEAR":
            self.wifi = False
            return ["# ack cmd=WIFICLEAR"]
        if self.role == "rx" and _TIME.match(line):
            return ["# ack cmd=TIME now=2027-01-15T14:00:00+09:00"]
        m = _CH.match(line)
        if m and self.role == "rx":
            ch = int(m.group(1))
            if not 1 <= ch <= 13:
                return [f"# err cmd=CH reason=out_of_range arg={ch} min=1 max=13"]
            if self.relay_fails:
                return [f"# err cmd=CH reason={self.relay_fails} channel={ch} attempts=3 pico=off"]
            self.channel = ch
            return [f"# ack cmd=CH channel={ch} relay=ok acked=1 attempts=1 pico=off detour=0"]
        m = _TXPS.match(line)
        if m and self.role == "rx":
            want = float(m.group(1))
            if self.relay_fails:
                return [f"# err cmd=TXPS reason=lost_link want_dbm={want:.2f} attempts=3 "
                        "reverted=1"]
            self.tx_power_dbm = (want // TX_POWER_STEP_DBM) * TX_POWER_STEP_DBM - TX_POWER_STEP_DBM
            return [f"# ack cmd=TXPS want_dbm={want:.2f} dbm={self.tx_power_dbm:.2f} attempts=1"]
        return [f"{prefix} err cmd={line} reason=unknown"]  # 実物と同じく行をそのまま返す

    def spread(self) -> None:
        """自分の一覧を、同じ鍵を持つ、電波の届く古い機に渡す（合図を聞いた機が配る動きのまね）."""
        gid, key, roster, members = self.gid, self.key, self.roster, dict(self.members)
        for d in [*self.air, self]:
            if d.off or d.gid != gid or d.key != key or (d.roster >= roster and d is not self):
                continue
            own = [n for n, mac in members.items() if mac == d.mac]
            if own:
                d.node, d.members, d.roster = own[0], dict(members), roster
            else:
                d.gid, d.node, d.members, d.key, d.boot, d.roster = "0000", 0, {}, None, 0, 0

    def handle_node(self, line: str) -> list[str]:
        """csi-node の命令に応答する（知らない命令は名前だけを返す。鍵の断片を返さない）."""
        name = line.split()[0]
        if m := _GROUPSET.match(line):
            if self.refuse_pairset:
                return [f"# err cmd=GROUPSET reason={self.refuse_pairset}"]
            members = {int(n): mac for n, mac in
                       (item.split("=") for item in m.group(4).split(","))}
            if members.get(int(m.group(2))) != self.mac:
                return ["# err cmd=GROUPSET reason=not_me"]
            if m.group(1) == self.gid and int(m.group(5)) <= self.boot:
                return ["# err cmd=GROUPSET reason=boot_not_newer"]
            self.gid, self.node, self.members = m.group(1), int(m.group(2)), members
            self.boot, self.key = int(m.group(5)) + 1, m.group(6)
            self.roster = int(m.group(3))
            self.spread()
            return ["# ack cmd=GROUPSET restarting"]
        if line == "GROUPCLEAR":
            self.gid, self.node, self.members, self.key, self.boot = "0000", 0, {}, None, 0
            self.roster = 0
            return ["# ack cmd=GROUPCLEAR restarting"]
        if line == "WIFICLEAR":
            self.wifi = False
            return ["# ack cmd=WIFICLEAR"]
        if not self.paired:
            return [f"# err cmd={name} reason=no_key"]
        if m := _ROSTER.match(line):
            if int(m.group(1)) <= self.roster:
                return [f"# err cmd=ROSTER reason=not_newer roster={self.roster}"]
            self.roster = int(m.group(1))
            self.members = {int(n): mac for n, mac in
                            (item.split("=") for item in m.group(2).split(","))}
            reply = f"# ack cmd=ROSTER roster={self.roster} nodes={len(self.members)}"
            self.spread()
            return [reply]
        gone = [] if self.missing_nodes == "-" else [int(n) for n in self.missing_nodes.split(",")]
        if line == "MSTAT":
            rows = [f"# mstat node={n} state={'never' if n in gone else 'ok'} "
                    f"heard_ms={-1 if n in gone else 120} frames={0 if n in gone else 990} "
                    f"missing={0 if n in gone else 10} restarts=0 boot={self.boot} rssi_dbm=-40 "
                    f"tx_power_dbm={0 if n in gone else 19.5:.2f} {self.peer_roster(n)}"
                    for n in self.members if n != self.node]
            return [*rows, f"# ack cmd=MSTAT node={self.node} nodes={len(self.members)} "
                           f"channel={self.channel} missing={self.missing_nodes} "
                           f"rec={int(self.recording)} sid=7f3a91c2 sd=ready now=- "
                           f"tx_power_dbm=17.75 roster={self.roster} roster_next=0"]
        if m := _CH.match(line):
            if gone:
                return [f"# err cmd=CH reason=no_ack channel={m.group(1)} "
                        f"missing={self.missing_nodes} attempts=5 stay={self.channel}"]
            self.channel = int(m.group(1))
            return [f"# ack cmd=CH channel={self.channel} nodes={len(self.members)} attempts=1 "
                    "verify_ms=20"]
        if _TIME.match(line):
            return ["# ack cmd=TIME now=2027-01-15T14:00:00.000+09:00"]
        if name in ("MSTART", "MSTOP", "MMARK"):
            return [self.handle_recording(line)]
        if name in ("TXP", "STEP", "SDFMT", "SDROTATE"):
            return [self.handle_setting(name, line.split()[1])]
        if name == "ROLE":
            self.duty = line.split()[1].lower()
            return [f"# ack cmd=ROLE do={self.duty}"]
        return [f"# err cmd={name if name.isupper() else '?'} reason=unknown"]

    def handle_setting(self, name: str, value: str) -> str:
        """1 台ごとの設定に応答する（出力は記録中なら断る）."""
        if name == "TXP":
            if self.recording:
                return "# err cmd=TXP reason=recording"
            self.tx_power_dbm = float(value)
            return f"# ack cmd=TXP want_dbm={float(value):.2f} dbm={self.tx_power_dbm:.2f}"
        self.settings[name] = value
        if name == "STEP":
            auto = value == "AUTO"
            n = "1" if auto else value
            return f"# ack cmd=STEP step={n} sd_step={n} auto={int(auto)}"
        if name == "SDFMT":
            return f"# ack cmd=SDFMT format={value.lower()}"
        return f"# ack cmd=SDROTATE sec={value}"

    def peer_roster(self, node: int) -> str:
        """MSTAT の、他の機の一覧の欄."""
        other = next((d for d in self.air if d.mac == self.members[node]), None)
        roster = self.roster if other is None else other.roster
        state = "same" if roster == self.roster else "old" if roster < self.roster else "new"
        return f"roster={roster} roster_next=0 list={state}"

    def handle_recording(self, line: str) -> str:
        """記録の開始・停止・印に応答する."""
        name = line.split()[0]
        if self.recording == (name == "MSTART"):
            reason = "already_recording" if self.recording else "not_recording"
            return f"# err cmd={name} reason={reason}"
        ok = ",".join(str(n) for n in self.members if str(n) not in self.missing_nodes.split(","))
        if name == "MMARK":
            return (f"# ack cmd=MMARK ev={self.node}-{self.boot}-1 ok={ok} "
                    f"missing={self.missing_nodes}")
        self.recording = name == "MSTART"
        cards = ",".join(n for n in ok.split(",") if n not in self.no_card.split(",")) or "-"
        return (f"# ack cmd={name} sid=7f3a91c2 epoch=1 nodes={len(self.members)} ok={ok} "
                f"missing={self.missing_nodes} recording={cards} no_card={self.no_card} error=-")


class FakePort:
    """偽のシリアルポート（違うボーレートで開くと応答は化けて届く）."""

    def __init__(self, device: FakeDevice | None, baud: int,
                 noise: list[str] | None = None) -> None:
        """開いた直後に届く行（noise）を積んでおく."""
        self.device = device
        self.baud = baud
        self.out: deque[bytes] = deque(line.encode() + b"\n" for line in (noise or []))
        self.closed = False
        self.buf = b""

    def write(self, data: bytes) -> int:
        """命令を受け取り、応答を積む."""
        self.buf += data
        while b"\n" in self.buf:
            raw, self.buf = self.buf.split(b"\n", 1)
            if self.device is None or self.device.boots > 0:  # 起動中に届いた命令は消える
                continue
            for reply in self.device.handle(raw.decode(errors="replace")):
                self.out.append(reply.encode() + b"\n" if self.baud == self.device.baud
                                else b"\xff\xfe garbage\n")
        return len(data)

    def readline(self) -> bytes:
        """1 行を返す（無ければ空。起動の途中なら、起動を 1 回終えて起動の行を返す）."""
        if self.out:
            return self.out.popleft()
        if self.device is not None and self.device.boots > 0:
            self.device.boots -= 1
            self.buf = BOOT_NOISE  # 実物: 起動中に受け口へ入った 1 文字が、次の命令の頭に付く
            line = self.device.boot_line()
            return line.encode() + b"\n" if self.baud == self.device.baud else b"\xff\xfe\n"
        return b""

    def reset_input_buffer(self) -> None:
        """届いていた行を捨てる."""
        self.out.clear()

    def close(self) -> None:
        """閉じる."""
        self.closed = True


class FakeClock:
    """呼ぶたびに進む時計（待ちのループをすぐ終わらせる）."""

    def __init__(self, step: float = 0.1) -> None:
        """step: 1 回呼ぶごとに進む時間 [sec]."""
        self.now = 0.0
        self.step = step

    def __call__(self) -> float:
        """今の時刻 [sec]."""
        self.now += self.step
        return self.now

    def sleep(self, sec: float) -> None:
        """待つ代わりに時計を進める."""
        self.now += sec


def make_opener(devices: dict[str, FakeDevice | None],
                opened: list[FakePort] | None = None) -> Callable[[str, int], FakePort]:
    """ポート名 → 偽の M5Stack Basic から、ports.Opener を作る（無いポートは OSError）."""
    def opener(port: str, baud: int) -> FakePort:
        if port not in devices:
            raise OSError(f"{port} を開けません")
        p = FakePort(devices[port], baud, noise=["CSI,123,partial"])
        if opened is not None:
            opened.append(p)
        return p
    return opener