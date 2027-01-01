"""CLI を外向きの中継(`egress_proxy.py`)越しに出すための環境変数を整える。

compose には `CHIEZO_BRIDGE_EGRESS`(中継の URL)を 1 つ書くだけにして、CLI が読む
名前へはここで配る。**名前の綴りが道具ごとに違う**ため —— curl は大文字の `HTTP_PROXY` を
読まず(CGI の `Proxy:` ヘッダーと取り違える攻撃を避けるため)小文字だけを見る。
Go(agy)・Rust(codex)・claude は大文字も読む。両方を置けば、どれが読んでも同じになる。

**Chiezo 本体へは中継を通さない**(`NO_PROXY`)。MCP の接続先のホスト名と、ループバックを
足す。中継は内側の住所を断るので、ここが抜けると MCP が繋がらなくなる。

CLI はブリッジの子プロセスとして起動し、環境をそのまま受け継ぐので、ブリッジの起動時に
1 回 `apply()` すれば全部に効く。
"""

from __future__ import annotations

import os
from collections.abc import MutableMapping
from urllib.parse import urlsplit

PROXY_NAMES = ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")
NO_PROXY_NAMES = ("NO_PROXY", "no_proxy")
# 中継を通さない名前。ループバックと、MCP の既定の接続先
ALWAYS_DIRECT = ("localhost", "127.0.0.1", "::1", "chiezo-app")
# MCP の接続先を書く環境変数(CLI ブリッジ / 会話ブリッジ)
MCP_URL_NAMES = ("CHIEZO_BRIDGE_MCP_URL", "CHIEZO_TALK_MCP_URL")


def apply(environ: MutableMapping[str, str] = os.environ) -> str:
    """`CHIEZO_BRIDGE_EGRESS` があれば、CLI が読む名前へ配る。配った URL を返す(無ければ空)。"""
    proxy = (environ.get("CHIEZO_BRIDGE_EGRESS") or "").strip()
    if not proxy:
        return ""
    for name in PROXY_NAMES:
        environ[name] = proxy
    direct: list[str] = []
    for name in NO_PROXY_NAMES:
        direct += [h.strip() for h in (environ.get(name) or "").split(",") if h.strip()]
    direct += ALWAYS_DIRECT
    for name in MCP_URL_NAMES:
        host = urlsplit((environ.get(name) or "").strip()).hostname
        if host:
            direct.append(host)
    joined = ",".join(dict.fromkeys(direct))
    for name in NO_PROXY_NAMES:
        environ[name] = joined
    return proxy
