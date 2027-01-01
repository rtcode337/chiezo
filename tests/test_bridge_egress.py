"""CLI ブリッジの外向きの出口(`bridge/egress_proxy.py` と `bridge/egress_env.py`)。

ブリッジは外へ出られないネットワークに置き、外へはこの中継 1 本だけで出す。
中継が断るのは「外の住所でない行き先」と「決めたポート以外」。
"""

from __future__ import annotations

import asyncio

import egress_env
import egress_proxy
import pytest


@pytest.mark.parametrize("address,outside", [
    ("93.184.215.14", True),
    ("2606:2800:21f:cb07:6820:80da:af6b:8b2c", True),
    ("192.168.0.10", False),
    ("10.0.0.5", False),
    ("172.18.0.2", False),
    ("127.0.0.1", False),
    ("::1", False),
    ("169.254.169.254", False),
    ("100.64.0.1", False),
    ("fd00::1", False),
    ("fe80::1%eth0", False),
    ("::ffff:192.168.0.10", False),
    ("::ffff:93.184.215.14", True),
    ("0.0.0.0", False),
    ("224.0.0.1", False),
    ("not-an-ip", False),
])
def test_only_public_addresses_are_outside(address, outside):
    assert egress_proxy.is_outside(address) is outside


@pytest.mark.parametrize("authority,host,port", [
    ("example.com:443", "example.com", 443),
    ("example.com", "example.com", 443),
    ("[2001:db8::1]:8443", "2001:db8::1", 8443),
    ("[2001:db8::1]", "2001:db8::1", 443),
])
def test_split_authority(authority, host, port):
    assert egress_proxy.split_authority(authority, 443) == (host, port)


def test_split_authority_refuses_a_bad_port():
    with pytest.raises(egress_proxy.Refused):
        egress_proxy.split_authority("example.com:http", 443)


def test_plain_request_is_rewritten_to_a_path_and_closed():
    """平文の http は、パスだけの要求行にして送る。**1 本の接続で次の要求を続けさせない**
    (続けられると、2 本目の行き先を確かめずに送ることになる)。"""
    head = (
        b"GET http://example.com/a?b=1 HTTP/1.1\r\nHost: example.com\r\n"
        b"Proxy-Authorization: x\r\nConnection: keep-alive\r\nAccept: */*\r\n\r\n"
    )
    host, port, rewritten = egress_proxy.plain_request(head)
    assert (host, port) == ("example.com", 80)
    text = rewritten.decode()
    assert text.startswith("GET /a?b=1 HTTP/1.1\r\n")
    assert "Proxy-Authorization" not in text
    assert "keep-alive" not in text
    assert text.endswith("Connection: close\r\n\r\n")


def test_plain_request_needs_an_absolute_http_url():
    with pytest.raises(egress_proxy.Refused):
        egress_proxy.plain_request(b"GET /a HTTP/1.1\r\nHost: x\r\n\r\n")


async def _ask(port: int, head: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(head)
    await writer.drain()
    data = await asyncio.wait_for(reader.read(4096), 5)
    writer.close()
    return data


@pytest.fixture()
def proxy():
    """ランダムなポートで中継を立てる。"""
    loop = asyncio.new_event_loop()
    server = loop.run_until_complete(
        asyncio.start_server(egress_proxy.handle, "127.0.0.1", 0, limit=egress_proxy.MAX_HEAD)
    )
    port = server.sockets[0].getsockname()[1]
    yield loop, port
    server.close()
    loop.run_until_complete(server.wait_closed())
    loop.close()


def test_inside_addresses_are_refused(proxy):
    loop, port = proxy
    for head in (
        b"CONNECT 127.0.0.1:443 HTTP/1.1\r\n\r\n",
        b"CONNECT localhost:443 HTTP/1.1\r\n\r\n",
        b"GET http://192.168.0.10/ HTTP/1.1\r\nHost: 192.168.0.10\r\n\r\n",
        b"GET http://[::1]/ HTTP/1.1\r\nHost: [::1]\r\n\r\n",
    ):
        reply = loop.run_until_complete(_ask(port, head))
        assert reply.startswith(b"HTTP/1.1 403"), head


def test_other_ports_are_refused(proxy):
    """外の住所でも、決めたポート以外は断る。"""
    loop, port = proxy
    reply = loop.run_until_complete(_ask(port, b"CONNECT example.com:22 HTTP/1.1\r\n\r\n"))
    assert reply.startswith(b"HTTP/1.1 403")


def test_it_connects_to_the_checked_address(proxy, monkeypatch):
    """確かめた住所へそのまま繋ぐ(名前を引き直させない)。ここでは手元の相手を外とみなす。"""
    loop, port = proxy
    seen: list[str] = []

    async def echo(reader, writer):
        seen.append((await reader.readuntil(b"\r\n\r\n")).decode())
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        await writer.drain()
        writer.close()

    target = loop.run_until_complete(asyncio.start_server(echo, "127.0.0.1", 0))
    target_port = target.sockets[0].getsockname()[1]
    monkeypatch.setattr(egress_proxy, "is_outside", lambda address: True)
    monkeypatch.setattr(egress_proxy, "ALLOWED_PORTS", frozenset({target_port}))
    head = (
        f"GET http://localhost:{target_port}/x HTTP/1.1\r\nHost: localhost\r\n\r\n".encode()
    )
    reply = loop.run_until_complete(_ask(port, head))
    target.close()
    assert reply.startswith(b"HTTP/1.1 200")
    assert seen and seen[0].startswith("GET /x HTTP/1.1")


def test_a_name_with_any_inside_address_is_refused(monkeypatch):
    """外と内の両方を返す名前は信用しない(どちらへ繋がるかが引くたびに変わりうる)。"""

    async def both(*_args, **_kwargs):
        return [
            (2, 1, 6, "", ("93.184.215.14", 443)),
            (2, 1, 6, "", ("192.168.0.10", 443)),
        ]

    async def run():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "getaddrinfo", both)
        with pytest.raises(egress_proxy.Refused):
            await egress_proxy.resolve_outside("mixed.example", 443)

    asyncio.run(run())


def test_env_is_spread_to_every_spelling():
    """curl は大文字の HTTP_PROXY を読まないので、大文字と小文字の両方に配る。"""
    env = {
        "CHIEZO_BRIDGE_EGRESS": "http://chiezo-egress:7017",
        "CHIEZO_BRIDGE_MCP_URL": "http://chiezo-app:7010/mcp/knowledge/",
        "NO_PROXY": "extra.internal",
    }
    assert egress_env.apply(env) == "http://chiezo-egress:7017"
    for name in egress_env.PROXY_NAMES:
        assert env[name] == "http://chiezo-egress:7017"
    for name in egress_env.NO_PROXY_NAMES:
        hosts = env[name].split(",")
        assert {"extra.internal", "chiezo-app", "localhost", "127.0.0.1"} <= set(hosts)
        assert len(hosts) == len(set(hosts))


def test_env_adds_the_mcp_host_when_it_is_not_the_default():
    env = {
        "CHIEZO_BRIDGE_EGRESS": "http://egress:7017",
        "CHIEZO_TALK_MCP_URL": "http://knowledge.lan:7010/mcp/knowledge/",
    }
    egress_env.apply(env)
    assert "knowledge.lan" in env["NO_PROXY"].split(",")


def test_env_is_left_alone_without_a_proxy():
    env = {"HTTPS_PROXY": "http://elsewhere:3128"}
    assert egress_env.apply(env) == ""
    assert env == {"HTTPS_PROXY": "http://elsewhere:3128"}
