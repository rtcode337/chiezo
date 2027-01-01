"""Chiezo を MCP(Streamable HTTP)でも喋らせる薄い層。

設計の要点:

- ツールの実体は `app/main.py` の REST エンドポイント関数そのもの。MCP 用に処理を
  書き直すと、必ず片方だけ直されて挙動がずれるので、意図的に同じ関数を呼ぶ。
  ただし FastAPI のエンドポイント関数は既定値が `Query(...)` オブジェクトなので、
  Python から直接呼ぶときは全パラメータを明示的に渡す必要がある(省略すると Query
  インスタンスがそのまま値として渡り、`if tag:` が常に真になるような静かな誤動作になる)。
  `tests/test_mcp.py` がシグネチャを突き合わせて渡し漏れを落とす。
- MCPServer は同期のツール関数をイベントループ上で直接呼ぶ(非同期関数だけ await する)。
  Chiezo のクエリは最大 5 秒ブロックしうるので、必ず `run_in_threadpool` に逃がす。
  そうしないと重いクエリ 1 本で API 全体(管理画面や他のリクエスト)が止まる。
- `stateless_http=True`。読み取り専用・LAN 内・セッションに持つ状態が無いので、
  セッション管理を挟む理由がない(複数ワーカーでも素直に動く)。
- トランスポートの設定は `build_mcp_app()` 側に持つ。mcp 2.x でサーバー本体の
  引数から ASGI アプリの引数へ移ったので、置き場もそちらへ寄せてある
  (サーバーの組み立てとマウントの仕方が分かれた)。
"""
from __future__ import annotations

import json
import os
from collections.abc import Callable
from types import SimpleNamespace
from typing import Annotated, Any, Literal

from fastapi import FastAPI, HTTPException
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool

from app import media, media_providers, notes

# doc のレスポンスはそのままモデルのコンテキストに載るので、REST(既定 0 = 無制限)より
# 短く切る。jawiki には 10 万字級の記事があり、既定で全文を返すと 1 回で窓を潰す。
MCP_DOC_MAX_CHARS = 4000

# 読むだけの道具に付ける印。**付けないと、相手は「書き込むかもしれない道具」として扱う。**
# 実測(Codex CLI 0.154.0): 対話の無い実行では確認を出せないので、そのまま断られる ——
#   mcp: chiezo/sources (failed)
#   MCP tool call requires approval, but approval policy is never
# 繋がっているのに 1 件も引けず、相手は「道具は無い」と答えて終わる。応答は普通に
# 返るので、やり取りの控えを開くまで気づけない。
#
# **付けるのは本当に読むだけのものに限る。** 覚える・消す・作る側(remember / update /
# forget / *_generate / transcribe)には付けない —— あちらは確認を挟ませてよい。
READ_ONLY = ToolAnnotations(read_only_hint=True)

INSTRUCTIONS = """\
LAN 内の読み取り専用ナレッジ API「Chiezo」。Wikipedia・OpenStreetMap・GeoNames・Overture
などの公開ダンプと、AI に集めさせたものをローカルの SQLite に取り込んであり、
オフライン・レート制限なしで引ける。
ここに載っている情報が要るときは、Web 検索や外部 API より先にこちらを使うこと。

使い方の原則:
- まず `search` で当たりを付け、必要な文書だけ `doc` を取る(いきなり全文を取らない)。
- 3 文字未満の語は全文検索できずタイトル前方一致にフォールバックする
  (応答の mode が title_prefix になる)。
- 「カテゴリ○○の記事を全部」のような列挙は `filter`(tag 指定)を使う。
  本文の全文検索で "Category:" 行を探すと、ソートキー付きの記事を静かに取りこぼす。
- どのソースが登録されているかは `sources` で分かる(ソースは増減するので、決め打ちせずに引く)。

`remember` / `recall` が見えている場合、Chiezo は短期記憶の置き場も兼ねている:
- ユーザーが「覚えておいて」と言ったこと、後から参照する価値のある調査結果は `remember`。
- 「さっき話したあの件」「先月の件」のように過去のやり取りを指されたら `recall`。
  曖昧な指され方のときは検索語を無理に作らず、`since` だけで新しい順に引くほうが当たる。
- 覚えた内容が古くなった・間違っていたら `update`(渡した項目だけ差し替え)。
  消すのは `forget` だが、**取り消せない**ので recall で内容を確かめてから。
- タグは `remember` の定義にある**定番の表記**に合わせる(表記の割れは絞り込みを壊す)。
"""


def _transport_security() -> TransportSecuritySettings:
    """Host / Origin の検証(DNS リバインディング対策)。

    SDK の既定は「localhost 系の Host しか受け付けない」で、そのままだと LAN の
    別マシンから `http://<LAN の IP>:7010/mcp` を叩いた時点で 421 になる。以前はそれを
    避けるために未設定なら検証ごと外していたが、外すと名前を向け直す攻撃に無防備になる。

    未設定のときは SDK 側の検証を切り、本体の関門(`main.refuse_requests_from_other_sites`、
    判定は `app/web_guard.py`)に任せる。関門は `/mcp` の外側にあり、Host も Origin も
    先に確かめている。SDK の一覧は完全一致と `名前:*` しか書けず「IP なら何でも」を
    表せないので、同じ判定を SDK の一覧では書けない。

    `CHIEZO_MCP_ALLOWED_HOSTS` を書いた環境は、これまでどおりその一覧だけで絞る
    (`<LAN の IP>:7010,localhost:*` のように、末尾 `:*` でポート任意を表せる)。
    """
    allowed = [h.strip() for h in os.environ.get("CHIEZO_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    if not allowed:
        return TransportSecuritySettings(validate_host=False, validate_origin=False)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed,
        allowed_origins=[f"http://{h}" for h in allowed] + [f"https://{h}" for h in allowed],
    )


def _request(app: FastAPI) -> Any:
    """エンドポイント関数に渡す最小の器。

    どの関数も `request.app.state.sources` しか触らないので、これで足りる
    (MCP 経由には本物の HTTP リクエストが存在しない)。
    """
    return SimpleNamespace(app=app)


def _call(fn: Callable[..., Any], **kwargs: Any) -> Any:
    """エンドポイント関数を呼び、HTTPException を MCP のツールエラーに翻訳する。

    HTTP のステータスコードは MCP には無いので、本文の JSON をそのまま文字列で返す
    (404 の candidates や 409 の移行案内など、モデルが次の手を決めるのに要る情報が
    detail に入っているため、握り潰さない)。
    """
    try:
        return fn(**kwargs)
    except HTTPException as e:
        detail = e.detail if isinstance(e.detail, dict) else {"error": str(e.detail)}
        raise ToolError(json.dumps(detail, ensure_ascii=False)) from None


def _peer(ctx: Context | None) -> str:
    """その道具を呼んだ相手の住所。取れなければ空(stdio など HTTP でない経路)。

    **見るのは接続元のアドレスだけ。** ヘッダは相手が名乗った値なので身元にならない。
    """
    if ctx is None:
        return ""
    try:
        request = getattr(ctx.request_context, "request", None)
    except (ValueError, AttributeError):
        # 道具の外から呼ばれた(リクエストが無い)
        return ""
    return str(getattr(getattr(request, "client", None), "host", "") or "")


def _refuse_bridge(ctx: Context | None, backend: str = "") -> None:
    """**Chiezo が動かしている CLI からの「作らせる」依頼を断る**
    (理由は `media.refuse_bridge_caller`。会話している相手が自分自身に頼むのは通る)。

    **REST の口と別に、ここでも見る必要がある。** あちらは住所で断っているが
    (`main._refuse_bridge_for`)、**MCP の道具はその検査を通らない** ——
    ここは REST の関数を直に呼ぶので、本物のリクエストの無い器を渡している
    (`_request`)。ブリッジが知識の口(`/mcp/knowledge`)ではなく生成の道具が出る
    `/mcp` に繋がっていると、**絵を頼んだ相手が道具からそのまま頼み返せた**。
    """
    _call(media.refuse_bridge_caller, host=_peer(ctx), backend=(backend or "").strip().lower())


def _refuse_bridge_writes(ctx: Context | None) -> None:
    """**Chiezo が動かしている CLI には、短期記憶へ書かせない**(remember / update / forget)。

    ブリッジの接続先は書く道具を出さない `/mcp/knowledge` だが、設定を 1 か所間違えれば
    `/mcp` に繋がる(配備で実際にあった)。REST の口は入口の中間層
    (`main.refuse_writes_from_the_cli`)が断っているが、**MCP の道具は REST の関数を直に
    呼ぶのでその検査を通らない** —— 生成の道具(`_refuse_bridge`)と同じ理由で、ここでも見る。
    """
    if media.bridge_addresses().get(_peer(ctx)):
        raise ToolError(json.dumps({
            "error": "この道具は、Chiezo が動かしている CLI からは使えません",
            "reason": "CLI からは知識を引く道具だけを開けています(覚えさせるのは人とアプリ)",
            "hint": "recall で読むことはできます",
        }, ensure_ascii=False))


def _caller(ctx: Context | None, requested_by: str) -> str:
    """誰が頼んだかとして残す名。**名乗りが無ければ User-Agent へ落とす**。

    MCP は 1 往復ごとに独立している(`stateless_http=True`)ので、`initialize` の
    clientInfo はツールを呼ぶ時点には残っていない —— 実際 `ctx.session.client_params`
    は None になる。毎回必ず届くのは HTTP のヘッダのほうなので、そこから拾う。
    """
    agent = ""
    if ctx is not None:
        headers = ctx.headers
        agent = (dict(headers).get("user-agent", "") if headers else "")
    return media.caller_name(requested_by, agent)


def build_mcp_app(mcp: MCPServer) -> Starlette:
    """MCP サーバーを `/mcp` にマウントできる ASGI アプリにする。

    トランスポート側の設定(ステートレス・待ち受けパス・Host 検証)は mcp 2.x で
    サーバー本体からこちらへ移った。呼ぶのは `app/main.py` の lifespan 1 か所だけだが、
    設定の意味はこのモジュールの話なのでここに置く。
    """
    return mcp.streamable_http_app(
        # マウント側で /mcp を担当するので、この app 自身はルート直下で待ち受ける
        streamable_http_path="/",
        stateless_http=True,
        transport_security=_transport_security(),
    )


def build_mcp(app: FastAPI, with_media: bool = True, with_writes: bool = True) -> MCPServer:
    """FastAPI アプリに紐づく MCP サーバーを組み立てて返す。

    `app/main.py` の末尾から呼ばれる。main を遅延 import しているのは循環参照を
    避けるため(呼ばれる時点で main の関数定義は済んでいる)。

    **`with_media=False` は CLI ブリッジ向けの口**(`/mcp/knowledge`)。
    絵・音・動画・声を作る道具を出さない —— **出すと、Chiezo が絵を頼んだ相手が
    Chiezo に絵を頼み返す**。実際に起きた: 1 枚頼んだだけで、頼まれた側が依頼文を
    英語に言い換えて別の相手へ 2 本、こちらの依頼文をそのまま 1 本、計 3 本を積んだ
    (どれも組名が無く、サイズだけがこちらの指定を引き継いでいたので足が付いた)。
    枠を余計に食うだけでなく、頼まれた側が描く前に別の生成を待つので**時間も伸びる**。

    **この口を分けるのは一段目の守り。** ブリッジは 3 つの CLI を包んでいるが、道具を
    名前で絞れるのは claude だけで(`--allowed-tools`)、codex と antigravity は
    起動時の `mcp add` で丸ごと繋がる —— **どの CLI にも効くつまみは接続先だけ**。

    **`with_writes=False` も同じ口のためのもの。** 短期記憶へ書く道具
    (remember / update / forget)を出さない —— あの口の相手は Chiezo 自身が動かして
    いる CLI で、無人で書けると、人が覚えさせたものと機械が書いたものが同じ置き場で
    混ざる。読むほう(recall)は残す。

    **二段目は道具そのもの**(`_refuse_bridge`)。接続先は設定で、**1 か所間違えれば
    ループが戻る** —— 実際、配備では `/mcp` に繋がっていた(`agy mcp list` の登録先が
    `http://chiezo-app:7010/mcp`)。作る道具は、呼んできた相手がブリッジなら断る。
    """
    from app import main as api

    mcp = MCPServer("chiezo", instructions=INSTRUCTIONS)

    @mcp.tool(annotations=READ_ONLY, description="登録済みソースの一覧(名前・種類・言語・文書数・スキーマ版)を返す。")
    async def sources() -> dict:
        return await run_in_threadpool(_call, api.list_sources, request=_request(app))

    @mcp.tool(annotations=READ_ONLY,
        description=(
            "全文検索。まずこれで当たりを付け、必要な文書だけ doc で取る。"
            "area / feature / bbox / tag で絞り込める(書式は filter と同じ。"
            "同名の別地物の取り違え防止に使う)。**まずは絞り込み無しで引くこと** — "
            "wikipedia 系のソースは feature / area を持たないので、付けると必ず 0 件になる"
            "(wikipedia を絞るなら tag = カテゴリ名)。**総件数は返らない**ので、"
            "「何件あるか」を知りたいときは filter を使う。"
            "3 文字未満の語はタイトル前方一致にフォールバックする(mode=title_prefix)。"
        )
    )
    async def search(
        source: str,
        q: str,
        limit: int = 10,
        offset: int = 0,
        area: str | None = None,
        feature: str | None = None,
        bbox: str | None = None,
        tag: str | None = None,
        include_removed: bool = False,
    ) -> dict:
        return await run_in_threadpool(
            _call, api.search,
            request=_request(app), source=source, q=q, limit=limit, offset=offset,
            area=area, feature=feature, bbox=bbox, tag=tag, include_removed=include_removed,
        )

    @mcp.tool(annotations=READ_ONLY,
        description=(
            "タイトル完全一致(別名も解決)で 1 文書を取る。"
            f"body は既定で {MCP_DOC_MAX_CHARS} 字に切る(全文が要るなら max_chars を上げる)。"
            "fields は title,opening,body,tags,links,updated_at,extra から選ぶ。"
            "絞り込み(area / feature)は同名の別地物を見分けるためのもので、"
            "**wikipedia 系のソースでは使わない**(持っていないので not found になる)。"
            "**座標(lat/lon)・住所・OSM タグは extra に入っている**"
            "(「近くの○○」を調べるなら、まず extra で座標を取り、その周りを filter の bbox で引く)。"
            "同名の別地物があるときは alternatives が付くので、area / feature / tag で絞る。"
        )
    )
    async def doc(
        source: str,
        title: str,
        fields: str | None = None,
        max_chars: int = MCP_DOC_MAX_CHARS,
        area: str | None = None,
        feature: str | None = None,
        bbox: str | None = None,
        tag: str | None = None,
        include_removed: bool = False,
    ) -> dict:
        return await run_in_threadpool(
            _call, api.get_doc_by_title,
            request=_request(app), source=source, title=title, fields=fields,
            max_chars=max_chars, area=area, feature=feature, bbox=bbox, tag=tag,
            include_removed=include_removed,
        )

    @mcp.tool(annotations=READ_ONLY,
        description=(
            "属性での一括抽出(全文検索ではなく等価・範囲条件の AND)。"
            "「カテゴリ○○の記事を全件」は tag、「京都府の博物館を全件」は feature+area、"
            "wikidata の Q 番号からの逆引きは wikidata を使う。"
            "**feature は OSM 由来の `key=value` 形式**(`tourism=museum` / `railway=station` /"
            " `amenity=restaurant` など。`museum` のような値だけでは 0 件になる)。"
            "area は所属行政区の名前(`京都府` など)、bbox は `min_lat,min_lon,max_lat,max_lon`。"
            "**feature / area / bbox を持つのは osm・geonames だけ**で、wikipedia 系のソースを"
            "これで絞ると 0 件になる(wikipedia は tag = カテゴリ名で絞る)。"
            "tag の正確な名前は tags で確かめる。feature と tag はカンマ区切りで複数指定できる"
            "(その中は OR)。**件数を数えられるのはこの道具だけ**(total が返る。search は"
            "上位数件を返すだけで総数を持たない)。offset でページングする。"
            "order=newest で新しい順(溜まっていくソースだけ。「このタグの最新 N 件」)。"
        )
    )
    async def filter(
        source: str,
        feature: str | None = None,
        area: str | None = None,
        bbox: str | None = None,
        wikidata: str | None = None,
        tag: str | None = None,
        fields: str | None = None,
        limit: int = 50,
        offset: int = 0,
        max_chars: int = MCP_DOC_MAX_CHARS,
        include_removed: bool = False,
        order: Literal["rank", "newest"] = "rank",
    ) -> dict:
        return await run_in_threadpool(
            _call, api.filter_docs,
            request=_request(app), source=source, feature=feature, area=area, bbox=bbox,
            wikidata=wikidata, tag=tag, fields=fields, limit=limit, offset=offset,
            max_chars=max_chars, include_removed=include_removed, order=order,
        )

    @mcp.tool(annotations=READ_ONLY,
        description=(
            "タグ名(Wikipedia のカテゴリ等)を文書数つきで列挙する。"
            "filter の tag は完全一致なので、名前が不確かなときは先にこれで実在する名前を確かめる。"
            "prefix は前方一致(速い)、contains は部分一致(索引が効かず遅い)。"
        )
    )
    async def tags(
        source: str,
        prefix: str | None = None,
        contains: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        return await run_in_threadpool(
            _call, api.list_tags,
            request=_request(app), source=source, prefix=prefix, contains=contains,
            limit=limit, offset=offset,
        )

    @mcp.tool(annotations=READ_ONLY, description=(
        "**SQL でソースを直に引く**(SELECT だけ・読むだけ)。search / filter で"
        "数えられないことのための道具 —— **タグの共起・期間ごとの件数・上位 N**。"
        "書き込み・ATTACH・PRAGMA・複数文は落とす。LIMIT は付けなくてよい"
        "(こちらで付ける)。時間切れあり。**エラーはそのまま返る**ので、"
        "列名や表名を間違えたら読んで直すこと。"
        "主な表(どのソースも同じ形): "
        "docs(doc_id, title, opening, body, tags, links, updated_at, rank_score, extra。"
        "tags/links/extra は JSON。feature/area/lat/lon/wikidata は extra からの生成列)、"
        "doc_tags(tag, doc_id。**共起を数えるならここ**)、"
        "tag_counts(tag, docs)、aliases(alias, doc_id)、doc_coords(lat, lon, doc_id)、"
        "docs_fts(title, body。MATCH で引く)。"
        "例: SELECT a.tag, b.tag, COUNT(*) c FROM doc_tags a JOIN doc_tags b"
        " ON a.doc_id = b.doc_id AND a.tag < b.tag GROUP BY 1, 2 ORDER BY c DESC"
    ))
    async def query(
        source: str,
        sql: Annotated[str, Field(description="SELECT(または WITH … SELECT)を 1 文")],
        limit: int = 50,
    ) -> dict:
        return await run_in_threadpool(
            _call, api.query_source,
            request=_request(app), source=source,
            body=api.SourceQuery(sql=sql, limit=limit),
        )

    @mcp.tool(annotations=READ_ONLY, description=(
        "**新しい順**に文書を並べる。「この 1 日で何が入ったか」を引くための道具で、"
        "search(語が要る)でも filter(タグや属性)でも取れない読み方。"
        "対応しているのは**溜まっていくソース**だけ(集めたもの・覚えたこと)——"
        "ダンプ由来のソースは 409 で断る(updated_at が新しさを表さないため)。"
        "since にこの道具が返した updated_at を渡すと、その続きだけを取り直せる"
        "(**その時刻を含む**ので、同じものが 1 件返りうる。doc_id で落とす)。"
    ))
    async def recent(
        source: str,
        since: str | None = None,
        limit: int = 20,
        offset: int = 0,
        fields: str | None = None,
        max_chars: int = 0,
        include_removed: bool = False,
    ) -> dict:
        return await run_in_threadpool(
            _call, api.recent_docs,
            request=_request(app), source=source, since=since,
            limit=limit, offset=offset, fields=fields, max_chars=max_chars,
            include_removed=include_removed,
        )

    @mcp.tool(annotations=READ_ONLY, description=(
        "集める層の**区画に入っているもの**を全部返す。"
        "区画は「この範囲の全員」を並べて漏れを問う単位なので、"
        "「この範囲に他に誰がいるか」「もう入っているか」はここで確かめる。"
        "**消えたもの(_chiezo_removed が付いたもの)も返る** —— 何を外したのかが"
        "分からないと、同じものをもう一度挙げることになる。"
        "鍵は依頼文に書かれている区画の鍵をそのまま渡す。"
    ))
    async def collect_partition(
        name: str, key: str, limit: int = 200, offset: int = 0
    ) -> dict:
        return await run_in_threadpool(
            _call, api.collect_partition,
            request=_request(app), name=name, key=key, limit=limit, offset=offset,
        )

    @mcp.tool(
        annotations=READ_ONLY,
        description="タイトルの前方一致候補を返す。表記揺れの確認や短い語の引き当てに使う。")
    async def titles(
        source: str, prefix: str, limit: int = 20, include_removed: bool = False
    ) -> dict:
        return await run_in_threadpool(
            _call, api.titles,
            request=_request(app), source=source, prefix=prefix, limit=limit,
            include_removed=include_removed,
        )

    @mcp.tool(annotations=READ_ONLY, description=(
        "その文書から出ているリンク(関連文書のタイトル)の一覧を返す。"
        "出リンクのみで、被リンク(この文書を指している文書)は取れない。"
        "本文の出現順そのままなので重複があり、`記事名#節名` の形も混じる。"
        "doc に渡す前に重複を落として `#` の前で切ること。"
    ))
    async def links(source: str, title: str) -> dict:
        return await run_in_threadpool(
            _call, api.links,
            request=_request(app), source=source, title=title, direction="out",
        )

    # notes(短期記憶)は無効なこともあるので、有効なときだけ道具を出す。
    # ツール定義は常時コンテキストに載るため、使えないものを並べない。
    if notes.is_enabled():
        _register_memory_tools(mcp, app, writes=with_writes)

    # 絵と音の生成も同じ扱い —— 置き場が無い・「答える」層が止まっているなら道具ごと出さない
    if with_media and media.tools_enabled():
        _register_image_tools(mcp)
        _register_audio_tools(mcp)
        _register_video_tools(mcp)
        _register_voice_tools(mcp)

    return mcp


def _register_image_tools(mcp: MCPServer) -> None:
    """絵を描く道具。知識を引く道具とは別の仕事だが、MCP の登録先を増やさないために
    同じサーバーに載せている。

    画像そのものは返さない(1 枚 1〜2MB あり、道具の結果はまるごと呼び出し側の
    コンテキストに載る)。返すのは保存先のパスと URL で、要るときだけ取りに来てもらう。
    描き終わるのを待たない —— 生成は数秒〜数分かかり、待つと呼び出し側が先に切れる。
    """

    @mcp.tool(description=(
        "画像を生成する(ゲーム素材・図版など)。**すぐには返らない** —— job_id を返すので "
        "image_status で仕上がりを確認する。返るのは保存先のパスと URL で、画像そのものは返さない。"
        "backend は image_backends で選べる相手を確認できる"
        "(既定は一覧の先頭 = 出来のよい相手。枠を使いたくないときは comfyui を名指しする)。"
        "**size は image_backends が返す一覧から選ぶ** —— 自前の GPU は一覧以外を受け付けない"
        "(モデルの学習解像度を外れると絵が崩れるため)。アイコンのような小さい素材が要るときも、"
        "一覧のサイズで描いてから手元で縮小する。"
        "**seed を指定すると同じ絵を作り直せる**(ComfyUI のみ。指定しなければ毎回振り直す)。"
        "**前の絵を元にできる**(どちらも image_status が返すパスか URL を渡す):"
        "**edit = これを直す** —— 直す箇所以外は変えない。prompt には「どこをどう変えるか」"
        "だけ書く。**reference = これを参考に別のものを描く** —— 絵柄・線・色・比率を"
        "合わせたまま、中身は新しく描く(同じ絵柄で別のキャラを揃えるときに使う)。"
        "**一から描き直させると絵柄もポーズも毎回振れる**ので、揃えたいときは必ずどちらかを渡す。"
        "**元にできる相手は限られる**ので、出来ない相手を名指しすると 400 で断られる。"
    ))
    async def image_generate(
        prompt: str,
        backend: str = "",
        model: str = "",
        size: str = "1024x1024",
        seed: int = 0,
        count: int = 1,
        negative: str = "",
        group: str = "",
        edit: str = "",
        reference: str | list[str] = "",
        pose: Annotated[str, Field(description=(
            "姿勢の見本（骨組みを描いた絵）のパスか URL。**この姿勢で描かせる** —— "
            "edit / reference とは役割が別で、あちらは「これを直す / 絵柄を合わせる」。"
            "**言葉で姿勢は伝わらない**ので、逆の足を前に出すような指定はここで渡す"))] = "",
        requested_by: Annotated[str, Field(description=(
            "あなたの名乗り(例: claude-code)。**必ず入れる** —— 同じ表に外のアプリと無人で回る層が並ぶので、"
            "名乗りが無いと、後から見て誰が枠を食ったのか追えない"))] = "",
        ctx: Context | None = None,
    ) -> dict:
        from app import main as api

        _refuse_bridge(ctx, backend)
        source, mode, ref = await api._source_image(edit, reference)
        return _call(
            media.start_image_job,
            prompt=prompt,
            backend=backend,
            model=model,
            size=size,
            seed=seed,
            count=count,
            negative=negative,
            group=group,
            sources=source,
            source_mode=mode,
            source_refs=ref,
            pose=await media.load_image(*api._edit_source(pose)) if pose else b"",
            pose_ref=pose,
            requested_by=_caller(ctx, requested_by),
        )

    @mcp.tool(description=(
        "文章を書かせる(シナリオ・記事・案の下書きなど)。**すぐには返らない** —— "
        "job_id を返すので text_status で仕上がりを確認する。返るのは保存先のパスと URL で、"
        "本文そのものは返らない(要るならそのパスを読む)。"
        "**`/v1/ai/complete` との違いは、結果が job として残ること。** "
        "group に同じ名前を付けて何案か頼むと、管理画面の「見比べ」に並んで"
        "**人が読み比べて採用できる** —— 長い文章を会話に貼って読ませるより早く、"
        "別のやり取りにいる人にも渡せる。選ばれたものは media_picks で引く。"
        "backend は ai_backends の相手(codex / antigravity など)。空なら先頭の相手。"
    ))
    async def text_generate(
        prompt: str,
        backend: str = "",
        model: str = "",
        effort: str = "",
        group: str = "",
        requested_by: Annotated[str, Field(description=(
            "あなたの名乗り(例: claude-code)。**必ず入れる** —— 同じ表に外のアプリと無人で回る層が並ぶので、"
            "名乗りが無いと、後から見て誰が枠を食ったのか追えない"))] = "",
        ctx: Context | None = None,
    ) -> dict:
        _refuse_bridge(ctx, backend)
        return _call(
            media.start_text_job,
            prompt=prompt, backend=backend, model=model, effort=effort, group=group,
            requested_by=_caller(ctx, requested_by),
        )

    @mcp.tool(annotations=READ_ONLY, description=(
        "text_generate の仕上がりを確認する。state は queued / running / done / failed。"
        "done なら files に保存先のパスと URL(.md)が入る。**本文は返らない**ので、"
        "読むならそのパスを開く。seconds には書かれた文字数が入っている。"
    ))
    async def text_status(job_id: str) -> dict:
        job = media.get_job(job_id)
        if job is None:
            raise ValueError(f"unknown job: {job_id}")
        return job

    @mcp.tool(annotations=READ_ONLY, description=(
        "image_generate の仕上がりを確認する。state は queued / running / done / "
        "partial(一部だけ描けた)/ failed。done なら files に保存先のパスと URL、"
        "使われた seed とモデルが入る。"
    ))
    async def image_status(job_id: str) -> dict:
        job = media.get_job(job_id)
        if job is None:
            raise ValueError(f"unknown job: {job_id}")
        return job

    @mcp.tool(annotations=READ_ONLY, description=(
        "絵を頼める相手(自前の GPU・外部サービス)と、その相手で選べるモデル・サイズを返す。"
        "使えない相手も理由つきで出る。"
    ))
    async def image_backends() -> dict:
        return {"backends": await media.backends()}


def _register_audio_tools(mcp: MCPServer) -> None:
    """音を作る道具。絵と同じ作り(頼む・確かめる・相手を知る)で、違うのは語彙だけ。

    絵と分けてあるのは、頼むときに要るものが違うから —— 絵はサイズ、音は種類と長さ。
    1 つの道具に混ぜると、どちらにも効かない引数が並んで説明が読めなくなる。
    """

    @mcp.tool(description=(
        "効果音や BGM を生成する(ゲームの音素材など)。**すぐには返らない** —— job_id を返すので "
        "audio_status で仕上がりを確認する。返るのは保存先のパスと URL で、音そのものは返さない。"
        "sound は sfx(効果音)/ music(曲)で、**相手によって頼める種類が違う**"
        "(audio_backends で確かめる。既定は一覧の先頭 = 出来のよい相手。"
        "枠を使いたくないときは comfyui を名指しする)。"
        "seconds は長さ(秒)。**上限を超えると断る**ので、長い曲は上限の大きい相手を選ぶ。"
        "**長さを指定できない相手もいる**(Lyria は尺がモデルで決まる)。"
        "lyrics を空にすると器楽として頼む(BGM は歌が入ると台詞と喧嘩する)。"
        "loop は繋いで鳴らせる素材にしたいとき(効くのは ElevenLabs の効果音だけ)。"
        "**seed を指定すると同じ音を作り直せる**(ComfyUI のみ)。"
    ))
    async def audio_generate(
        prompt: str,
        sound: str = "sfx",
        backend: str = "",
        model: str = "",
        seconds: float = 0,
        seed: int = 0,
        count: int = 1,
        lyrics: str = "",
        negative: str = "",
        loop: bool = False,
        group: str = "",
        reference: str = "",
        requested_by: Annotated[str, Field(description=(
            "あなたの名乗り(例: claude-code)。**必ず入れる** —— 同じ表に外のアプリと無人で回る層が並ぶので、"
            "名乗りが無いと、後から見て誰が枠を食ったのか追えない"))] = "",
        ctx: Context | None = None,
    ) -> dict:
        from app import main as api

        source = await media.load_image(*api._edit_source(reference)) if reference else b""
        _refuse_bridge(ctx, backend)
        return _call(
            media.start_audio_job,
            prompt=prompt,
            sound=sound,
            backend=backend,
            model=model,
            seconds=seconds,
            seed=seed,
            count=count,
            lyrics=lyrics,
            negative=negative,
            loop=loop,
            group=group,
            source=source,
            source_ref=reference,
            requested_by=_caller(ctx, requested_by),
        )

    @mcp.tool(annotations=READ_ONLY, description=(
        "**人が画面で選んだ案**を返す。何案か作って group で束ねておくと、"
        "管理画面の「見比べ」で聴き比べ・見比べたうえで採用が押される。"
        "ここを引けば、どれが選ばれたか(と、添えられた一言)が分かる。"
        "group を渡すとその組だけ。**会話で番号を聞くのではなく、ここを見ること** —— "
        "選ぶ人と頼んだ側が別のやり取りにいても拾える。"
    ))
    async def media_picks(limit: int = 20, group: str = "") -> dict:
        return {"picks": media.picked_jobs(limit, group)}

    @mcp.tool(annotations=READ_ONLY, description=(
        "audio_generate の仕上がりを確認する。state は queued / running / done / "
        "partial(一部だけ出来た)/ failed。done なら files に保存先のパスと URL、"
        "使われた seed とモデル、実際の長さが入る。"
    ))
    async def audio_status(job_id: str) -> dict:
        job = media.get_job(job_id)
        if job is None:
            raise ValueError(f"unknown job: {job_id}")
        return job

    @mcp.tool(annotations=READ_ONLY, description=(
        "音を頼める相手(自前の GPU・外部サービス)と、その相手で選べるモデル・"
        "頼める種類と長さの上限を返す。使えない相手も理由つきで出る。"
        "sounds の値が 0 の種類は「長さを指定できない」("
        "モデルごとに尺が決まっている)。"
    ))
    async def audio_backends() -> dict:
        return {"backends": await media.backends(media_providers.KIND_AUDIO)}


def _register_video_tools(mcp: MCPServer) -> None:
    """動画を作る道具。絵・音と同じ作り(頼む・確かめる・相手を知る)。

    違うのは待ち時間の桁で、絵が数十秒なのに対して動画は数分〜十数分かかる ——
    道具の説明にそれを書いておかないと、呼んだ側が数秒おきに status を叩き続ける。
    """

    @mcp.tool(description=(
        "動画を生成する。**すぐには返らない** —— job_id を返すので video_status で"
        "仕上がりを確認する。**絵より遥かに待つ**(数分〜十数分)ので、間を空けて引きに来ること。"
        "返るのは保存先のパスと URL で、動画そのものは返さない。"
        "backend は video_backends で選べる相手を確認できる"
        "(既定は一覧の先頭 = 出来のよい相手。枠を使いたくないときは comfyui を名指しする)。"
        "**seconds は video_backends が返す一覧の値だけ** —— 相手ごとに飛び飛びで"
        "(Sora は 4/8/12、Veo は 4/6/8)、一覧に無い値は断る(黙って丸めない)。"
        "**尺を指定できない相手もいる**(Gemini Omni Flash はモデルが決める)。"
        "size も一覧から選ぶ。audio=true で音つきにできる(効くのは Veo 系だけ)。"
        "**1 本で数十 MB あり、置き場は 14 日で掃除される**ので、要るものは早めに引き取ること。"
    ))
    async def video_generate(
        prompt: str,
        backend: str = "",
        model: str = "",
        size: str = "1280x720",
        seconds: float = 0,
        seed: int = 0,
        count: int = 1,
        negative: str = "",
        audio: bool = True,
        group: str = "",
        requested_by: Annotated[str, Field(description=(
            "あなたの名乗り(例: claude-code)。**必ず入れる** —— 同じ表に外のアプリと無人で回る層が並ぶので、"
            "名乗りが無いと、後から見て誰が枠を食ったのか追えない"))] = "",
        ctx: Context | None = None,
    ) -> dict:
        _refuse_bridge(ctx, backend)
        return _call(
            media.start_video_job,
            prompt=prompt,
            backend=backend,
            model=model,
            size=size,
            seconds=seconds,
            seed=seed,
            count=count,
            negative=negative,
            audio=audio,
            group=group,
            requested_by=_caller(ctx, requested_by),
        )

    @mcp.tool(annotations=READ_ONLY, description=(
        "video_generate の仕上がりを確認する。state は queued / running / done / "
        "partial(一部だけ出来た)/ failed。done なら files に保存先のパスと URL、"
        "使われた seed とモデル、実際の長さが入る。"
    ))
    async def video_status(job_id: str) -> dict:
        job = media.get_job(job_id)
        if job is None:
            raise ValueError(f"unknown job: {job_id}")
        return job

    @mcp.tool(annotations=READ_ONLY, description=(
        "動画を頼める相手(自前の GPU・外部サービス)と、その相手で選べるモデル・"
        "サイズ・**受け付ける尺の一覧**を返す。使えない相手も理由つきで出る。"
        "seconds が空の相手は「尺を指定できない」(モデルごとに決まっている)。"
    ))
    async def video_backends() -> dict:
        return {"backends": await media.backends(media_providers.KIND_VIDEO)}


def _register_voice_tools(mcp: MCPServer) -> None:
    """声の道具。向きが逆の 2 つ(読み上げと文字起こし)を 1 か所にまとめてある。

    文字起こしだけ job にならない。 返るのが文字(数 KB)なので、置き場も掃除も
    要らず、その場で返すほうが呼ぶ側の手数が少ない。
    """

    @mcp.tool(description=(
        "文章を読み上げて音声にする(TTS)。**すぐには返らない** —— job_id を返すので "
        "speech_status で仕上がりを確認する。返るのは保存先のパスと URL。"
        "text は読み上げる文章そのもの(絵や音のような「こういうものを作って」ではない)。"
        "voice は speech_backends が返す声から選ぶ(空なら相手の既定)。"
        "**自前の GPU には頼めない** —— ComfyUI 本体に TTS のノードが無いため。"
        "instructions で読み方を指示できる(効くのは OpenAI の gpt-4o-mini-tts だけ)。"
    ))
    async def speech_generate(
        text: str,
        backend: str = "",
        model: str = "",
        voice: str = "",
        speed: float = 1.0,
        language: str = "",
        instructions: str = "",
        count: int = 1,
        group: str = "",
        requested_by: Annotated[str, Field(description=(
            "あなたの名乗り(例: claude-code)。**必ず入れる** —— 同じ表に外のアプリと無人で回る層が並ぶので、"
            "名乗りが無いと、後から見て誰が枠を食ったのか追えない"))] = "",
        ctx: Context | None = None,
    ) -> dict:
        _refuse_bridge(ctx, backend)
        return _call(
            media.start_speech_job,
            text=text,
            backend=backend,
            model=model,
            voice=voice,
            speed=speed,
            language=language,
            instructions=instructions,
            count=count,
            group=group,
            requested_by=_caller(ctx, requested_by),
        )

    @mcp.tool(annotations=READ_ONLY, description=(
        "speech_generate の仕上がりを確認する。state は queued / running / done / "
        "partial / failed。done なら files に保存先のパスと URL が入る。"
    ))
    async def speech_status(job_id: str) -> dict:
        job = media.get_job(job_id)
        if job is None:
            raise ValueError(f"unknown job: {job_id}")
        return job

    @mcp.tool(description=(
        "音声を文字にする(STT)。**この道具だけ待たない** —— その場で文字が返る。"
        "渡せるのは path(chiezo が作ったもの。speech_generate や audio_generate が返す "
        "/media/… のパス)か url(サーバーから届くもの)。"
        "**頼んだ人の手元のファイルは渡せない** —— chiezo はコンテナの中で動いていて、"
        "そちらのディスクが見えないため(その場合は POST /v1/media/transcribe に "
        "multipart で送る)。"
        "**OpenAI は 25MB までしか受け取らない**ので、長い音は切り分けるか他の相手を選ぶ。"
    ))
    async def transcribe(
        path: str = "",
        url: str = "",
        backend: str = "",
        model: str = "",
        language: str = "",
        ctx: Context | None = None,
    ) -> dict:
        _refuse_bridge(ctx, backend)
        data, name, mime = await media.load_audio(path=path, url=url)
        return await media.transcribe(
            data=data, filename=name, mime=mime,
            backend=backend, model=model, language=language,
        )

    @mcp.tool(annotations=READ_ONLY, description=(
        "読み上げ・文字起こしを頼める相手と、選べるモデル・声を返す。"
        "使えない相手も理由つきで出る。kind は speech(読み上げ)/ transcribe(文字起こし)。"
    ))
    async def voice_backends(kind: str = "speech") -> dict:
        if kind not in (media_providers.KIND_SPEECH, media_providers.KIND_TRANSCRIBE):
            raise ValueError("kind は speech / transcribe のどちらかにしてください")
        return {"backends": await media.backends(kind), "kind": kind}


def _register_memory_tools(mcp: MCPServer, app: FastAPI, writes: bool = True) -> None:
    """覚える・思い出す・書き換える・忘れるの 4 つ。

    remember / recall があることの意味は「常駐するのはこの定義(数百字)だけで、
    覚えた中身は引いたときにしかコンテキストに載らない」こと。CLAUDE.md や記憶ファイルは
    毎回全部載るので、件数が増えるほど関係ない話にもトークンを払うことになる。
    update / forget は溜めたものの手入れ —— 古くなって誤解を招くメモを直せないと、
    想起の置き場として信用できなくなる。

    **書き込む 3 つは `writes=False` で出さない**(`/mcp/knowledge`)。あの口に繋ぐのは
    Chiezo 自身が動かしている CLI で、**集める回や答える回が無人で書けると、人が
    覚えさせたものと機械が書いたものが同じ置き場で混ざる** —— 増えるのに気づくのは
    溜まった後になる。読むほう(recall)は残す:覚えたことを踏まえて集めさせたい場面はある。
    """
    from app import main as api

    @mcp.tool(annotations=READ_ONLY, description=(
        "以前 remember で保存したことを思い出す。**新しい順**に返る。"
        "「さっき話したあの件」「先月お願いしたあれ」のように過去のやり取りを"
        "指されたら、まずこれを引くこと。"
        "q は全文検索(trigram なので 3 文字以上の語が要る)。"
        "**曖昧な指され方をしたときは q を省いて since だけで引くほうが当たる**"
        "(「あの件」は語が一致しないため)。since/until は 2026-07-31 の形でよい。"
        f"本文は既定で {notes.RECALL_MAX_CHARS_DEFAULT} 文字までしか返らない"
        "(切れたものは truncated: true が付く)。全文が要るなら doc に doc_id を渡す。"
    ))
    async def recall(
        q: str | None = None,
        since: str | None = None,
        until: str | None = None,
        tag: str | None = None,
        limit: int = 20,
        offset: int = 0,
        fields: Annotated[str | None, Field(description=(
            "返す項目をカンマ区切りで選ぶ("
            f"{', '.join(notes.RECALL_FIELDS)})。当たりを付けるだけなら "
            "title,updated_at,doc_id に絞ると本文を載せずに済む"
        ))] = None,
        max_chars: Annotated[int, Field(description=(
            "本文の頭から返す文字数。0 で切らない"
        ))] = notes.RECALL_MAX_CHARS_DEFAULT,
    ) -> dict:
        return await run_in_threadpool(
            _call, api.recall_notes,
            request=_request(app), q=q, since=since, until=until, tag=tag,
            limit=limit, offset=offset, fields=fields, max_chars=max_chars,
        )

    if not writes:
        return

    @mcp.tool(description=(
        "ユーザーが「覚えておいて」と言ったこと、後から参照する価値のある調査結果や"
        "決定事項を Chiezo に保存する。保存先はローカルで、外部には出ない。"
        "**text には内容そのものを書く**(「〜を調べた」のような見出しだけでは、"
        "後から読んでも何も分からない)。**後で読み返す自分に向けて、それだけで意味が通る"
        "文章にすること** — 挙げたものは列挙し、数値・固有名詞・日付はそのまま残す。"
        "長さの制限は無いので、要約して削るより残すほうがよい。"
        "title は省略してよい(本文の 1 行目から作る)。tags はカンマ区切りで、"
        "後から絞り込むのに使える。"
        + notes.tag_guide()
    ))
    async def remember(
        text: Annotated[str, Field(description=(
            "覚えておく内容そのもの。見出しや「〜について調べた」のような要約ラベルではなく、"
            "後から読んで意味が通る本文を入れる(列挙・数値・固有名詞をそのまま残す)"
        ))],
        title: Annotated[str | None, Field(description="省略時は本文の 1 行目から作る")] = None,
        tags: Annotated[str | None, Field(description="カンマ区切り")] = None,
        ctx: Context | None = None,
    ) -> dict:
        _refuse_bridge_writes(ctx)
        return await run_in_threadpool(
            _call, api.remember,
            request=_request(app), text=text, title=title, tags=tags, extra=None,
        )

    @mcp.tool(description=(
        "remember で保存したメモを書き換える。**渡した項目だけ**が差し替わり、"
        "渡さない項目は今のまま。tags はカンマ区切りで**丸ごと置き換え**"
        "(空文字を渡すと全部外れる)。updated_at が現在時刻になるので、"
        "書き換えたメモは recall の先頭に浮く。doc_id は recall で確かめてから使うこと。"
    ))
    async def update(
        doc_id: int,
        text: Annotated[str | None, Field(description="本文を差し替える。省略は今のまま")] = None,
        title: Annotated[str | None, Field(description="見出しを差し替える。省略は今のまま")] = None,
        tags: Annotated[str | None, Field(description=(
            "カンマ区切りで丸ごと置き換え。空文字で全部外す。省略は今のまま"
        ))] = None,
        ctx: Context | None = None,
    ) -> dict:
        _refuse_bridge_writes(ctx)
        return await run_in_threadpool(
            _call, api.update_note,
            request=_request(app), doc_id=doc_id, text=text, title=title, tags=tags,
            extra=None,
        )

    @mcp.tool(description=(
        "remember で保存したメモを 1 件消す。間違えて保存したもの・古くなって誤解を招く"
        "ものの削除用。**消すと戻せない**ので、doc_id は recall で内容を確かめてから使うこと。"
        "内容を直したいだけなら消さずに update を使う。"
    ))
    async def forget(doc_id: int, ctx: Context | None = None) -> dict:
        _refuse_bridge_writes(ctx)
        return await run_in_threadpool(
            _call, api.forget,
            request=_request(app), doc_id=doc_id,
        )
