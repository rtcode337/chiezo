"""CLI ブリッジの外向きの出口(HTTP の中継)。

ブリッジの中で動くのは道具を持ったエージェントで、**agy は道具を 1 つずつ許す口を
持たない**(シェルも持つ)。そこで**ブリッジを外へ出られないネットワーク(compose の
`internal`)に置き、外へ出る道をこの中継 1 本にする**。中継が断るのは次の 2 つ:

- **行き先が外の住所(グローバルアドレス)でないもの** —— LAN の機器、ホスト自身、
  Docker の内側。名前を引いた結果で判断し、**確かめたその住所へそのまま繋ぐ**
  (判断と接続で名前を引き直さない)
- **決めたポート以外**(既定は 80 と 443。`CHIEZO_EGRESS_PORTS`)

Chiezo 本体(`chiezo-app`)へは中継を通さず直に届く(`NO_PROXY`)。そちらの守りは
chiezo-app の入口(ブリッジから来た書き込みを断る中間層)が持つ。

**外へ出ること自体は止めない。** CLI は提供元の API へ出るし、web で調べる頼み方もする。
止めるのは「内側へ届くこと」。中に置くものも絞ってある(設定 DB は渡さない、相手ごとの写しだけ)。

受け付けるのは 2 つの形:
- `CONNECT host:port`(https。中身は見ずに素通しする)
- 絶対形の URL を持つ要求(`GET http://host/path HTTP/1.1`。平文の http)

標準ライブラリだけで書く(ブリッジのイメージに足す依存を増やさない)。
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import os
import socket
from urllib.parse import urlsplit

log = logging.getLogger("chiezo.egress")

PORT = int(os.environ.get("CHIEZO_EGRESS_PORT", "7017"))
# 通すポート。**既定は web の 2 つだけ** —— 提供元の API も web で調べる先もこの 2 つで
# 足りる。要らないポートは開けない
ALLOWED_PORTS = frozenset(
    int(p) for p in os.environ.get("CHIEZO_EGRESS_PORTS", "80,443").split(",") if p.strip()
)
# 要求の頭(要求行 + ヘッダー)の上限。これを超える頭は壊れているか嫌がらせとみなす
MAX_HEAD = 64 * 1024
# 頭が届くまでの待ち時間と、相手へ繋ぐまでの待ち時間
HEAD_TIMEOUT = 30.0
CONNECT_TIMEOUT = 15.0
# 同時に抱える接続の上限(CLI が並列に張る数 + web の取得で足りる大きさ)
MAX_CONNECTIONS = int(os.environ.get("CHIEZO_EGRESS_MAX_CONNECTIONS", "256"))


class Refused(Exception):
    """断る理由。`status` を中継の応答にそのまま使う。"""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


def is_outside(address: str) -> bool:
    """外の住所か。**グローバルアドレスだけを外とみなす**(プライベート・ループバック・
    リンクローカル・CGNAT・予約済みはどれも外ではない)。IPv4 射影の IPv6 は中身で見る。
    """
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


async def resolve_outside(host: str, port: int) -> list[tuple[int, str]]:
    """名前を引き、**外の住所だけ**を (家族, 住所) で返す。1 つでも内側が混ざれば断る ——
    外と内の両方を返す名前は、どちらへ繋がるかが引くたびに変わりうるので信用しない。
    """
    if port not in ALLOWED_PORTS:
        raise Refused(403, f"port {port} is not allowed")
    host = host.strip("[]")
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise Refused(502, "name not resolved") from exc
    found: list[tuple[int, str]] = []
    for family, _type, _proto, _canon, sockaddr in infos:
        address = sockaddr[0]
        if not is_outside(address):
            raise Refused(403, "destination is not a public address")
        if (family, address) not in found:
            found.append((family, address))
    if not found:
        raise Refused(502, "name not resolved")
    return found


async def open_outside(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """確かめた住所へ順に繋ぐ。**名前ではなく住所で繋ぐ**(引き直させない)。"""
    last: Exception | None = None
    for _family, address in await resolve_outside(host, port):
        try:
            return await asyncio.wait_for(
                asyncio.open_connection(address, port), CONNECT_TIMEOUT
            )
        except (OSError, TimeoutError) as exc:
            last = exc
    raise Refused(502, "cannot connect") from last


def split_authority(authority: str, default_port: int) -> tuple[str, int]:
    """`host:port` / `[v6]:port` / `host` を (host, port) に分ける。"""
    authority = authority.strip()
    if authority.startswith("["):
        host, _, rest = authority[1:].partition("]")
        port_text = rest[1:] if rest.startswith(":") else ""
    elif authority.count(":") == 1:
        host, _, port_text = authority.partition(":")
    else:
        host, port_text = authority, ""
    if not host:
        raise Refused(400, "no host")
    try:
        port = int(port_text) if port_text else default_port
    except ValueError as exc:
        raise Refused(400, "bad port") from exc
    return host, port


async def read_head(reader: asyncio.StreamReader) -> bytes:
    """要求の頭(空行まで)を読む。"""
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT)
    except asyncio.LimitOverrunError as exc:
        raise Refused(431, "request head too large") from exc
    except (asyncio.IncompleteReadError, TimeoutError) as exc:
        raise Refused(400, "incomplete request") from exc
    return head


def plain_request(head: bytes) -> tuple[str, int, bytes]:
    """平文 http の絶対形の要求を、相手へ送る形(パスだけの要求行)に書き直す。

    **`Proxy-*` のヘッダーは落とし、`Connection: close` にする**(1 本の接続で別の相手への
    要求を続けさせない —— 続けられると、2 本目の行き先を確かめずに送ることになる)。
    """
    lines = head.decode("latin-1").split("\r\n")
    method, target, version = [*lines[0].split(" "), "", "", ""][:3]
    url = urlsplit(target)
    if url.scheme != "http" or not url.hostname:
        raise Refused(400, "absolute http URL required")
    host, port = split_authority(url.netloc.rpartition("@")[2], 80)
    path = url.path or "/"
    if url.query:
        path += "?" + url.query
    kept = [
        line for line in lines[1:]
        if line and not line.lower().startswith(("proxy-", "connection:", "keep-alive:"))
    ]
    rewritten = "\r\n".join([f"{method} {path} {version}", *kept, "Connection: close", "", ""])
    return host, port, rewritten.encode("latin-1")


async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """片方向に流し続ける。相手が閉じたらこちらも書き側を閉じる。"""
    try:
        while chunk := await reader.read(65536):
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        with contextlib.suppress(Exception):
            if writer.can_write_eof():
                writer.write_eof()


async def relay(
    client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter,
    remote_r: asyncio.StreamReader, remote_w: asyncio.StreamWriter,
) -> None:
    """両方向に流す。どちらかが終わっても、もう片方が流し終えるまで待つ。"""
    await asyncio.gather(pipe(client_r, remote_w), pipe(remote_r, client_w))


async def refuse(writer: asyncio.StreamWriter, status: int, reason: str) -> None:
    body = reason.encode()
    writer.write(
        f"HTTP/1.1 {status} Refused\r\nContent-Type: text/plain\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body
    )
    with contextlib.suppress(Exception):
        await writer.drain()


_slots = asyncio.Semaphore(MAX_CONNECTIONS)


async def handle(client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter) -> None:
    remote_w: asyncio.StreamWriter | None = None
    target = "?"
    try:
        if _slots.locked():
            raise Refused(503, "too many connections")
        async with _slots:
            head = await read_head(client_r)
            request_line = head.split(b"\r\n", 1)[0].decode("latin-1")
            method, _, rest = request_line.partition(" ")
            if method.upper() == "CONNECT":
                host, port = split_authority(rest.split(" ", 1)[0], 443)
                target = f"{host}:{port}"
                remote_r, remote_w = await open_outside(host, port)
                client_w.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await client_w.drain()
            else:
                host, port, rewritten = plain_request(head)
                target = f"{host}:{port}"
                remote_r, remote_w = await open_outside(host, port)
                remote_w.write(rewritten)
                await remote_w.drain()
            log.info("pass %s %s", method.upper(), target)
            await relay(client_r, client_w, remote_r, remote_w)
    except Refused as exc:
        # 行き先(名前とポート)だけを残す。中身や問い合わせ文字列は残さない
        log.warning("refuse %s: %s", target, exc.reason)
        await refuse(client_w, exc.status, exc.reason)
    except (ConnectionError, TimeoutError):
        pass
    finally:
        for writer in (remote_w, client_w):
            if writer is not None:
                with contextlib.suppress(Exception):
                    writer.close()


async def serve(host: str = "0.0.0.0", port: int = PORT) -> None:
    server = await asyncio.start_server(handle, host, port, limit=MAX_HEAD)
    log.info("egress proxy on %s:%s (ports %s)", host, port, sorted(ALLOWED_PORTS))
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(serve())
