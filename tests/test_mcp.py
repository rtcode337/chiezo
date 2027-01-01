"""/mcp(MCP Streamable HTTP)のテスト。

トランスポートは stateless なので initialize のハンドシェイクなしに JSON-RPC を
1 発 POST できる。レスポンスは SSE フレームで返るので data: 行だけ拾う。
"""
import inspect
import json

import pytest
from fastapi.testclient import TestClient

MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}

# MCP ツール名 → 実体である REST エンドポイント関数名と、呼び出しに要る最小の引数。
# シグネチャ突き合わせテスト(下記)がこの表を使う。
TOOL_ENDPOINTS = {
    "sources": ("list_sources", {}),
    "search": ("search", {"source": "jawiki", "q": "東京"}),
    "doc": ("get_doc_by_title", {"source": "jawiki", "title": "東京都"}),
    "filter": ("filter_docs", {"source": "jawiki", "tag": "関東地方"}),
    "tags": ("list_tags", {"source": "jawiki"}),
    "titles": ("titles", {"source": "jawiki", "prefix": "東京"}),
    "links": ("links", {"source": "jawiki", "title": "東京都"}),
    # 新しい順に引く道具。jawiki は索引を持たないので 409 になるが、
    # ここで見ているのはシグネチャの一致なので相手は何でもよい
    "recent": ("recent_docs", {"source": "jawiki"}),
    # 集める層の区画。収集が無ければ 503 / 404 になるが、ここで見ているのは
    # シグネチャの一致なので中身は問わない
    "collect_partition": ("collect_partition", {"name": "news", "key": "あ〜ん"}),
    # SQL で直に引く道具。**body は Pydantic** なので、道具の側で組み立てている
    "query": ("query_source", {"source": "jawiki", "sql": "SELECT 1"}),
}


@pytest.fixture(scope="module")
def monkeypatch_module():
    mp = pytest.MonkeyPatch()
    yield mp
    mp.undo()


@pytest.fixture(scope="module")
def client(built_data_dir, monkeypatch_module):
    monkeypatch_module.setenv("CHIEZO_DATA_DIR", str(built_data_dir))
    from app.main import app

    with TestClient(app) as c:
        yield c


def rpc(client, method: str, params: dict | None = None, rpc_id: int = 1) -> dict:
    """JSON-RPC を 1 回投げ、SSE フレームから result / error を取り出す。"""
    return rpc_at(client, "/mcp/", method, params, rpc_id)


def rpc_at(client, path: str, method: str, params: dict | None = None, rpc_id: int = 1) -> dict:
    """口を指定して JSON-RPC を 1 回投げる(`/mcp/` と `/mcp/knowledge/` を比べるため)。"""
    res = client.post(
        path,
        headers=MCP_HEADERS,
        json={"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params or {}},
    )
    assert res.status_code == 200, res.text
    for line in res.text.splitlines():
        if line.startswith("data: "):
            return json.loads(line[len("data: "):])
    raise AssertionError(f"no data frame in response: {res.text!r}")


def call_tool(client, name: str, arguments: dict) -> dict:
    """tools/call の戻り(content[0].text の JSON)と isError を返す。

    エラー時は MCP 側が "Error executing tool <name>: " を前置きするので、
    最初の `{` 以降を JSON として読む。
    """
    body = rpc(client, "tools/call", {"name": name, "arguments": arguments})
    result = body["result"]
    text = result["content"][0]["text"]
    try:
        payload = json.loads(text[text.index("{"):])
    except ValueError:
        payload = {"_text": text}
    return {"isError": result.get("isError", False), "payload": payload}


class TestToolListing:
    def test_lists_all_tools(self, client):
        tools = {t["name"]: t for t in rpc(client, "tools/list")["result"]["tools"]}
        assert set(tools) == set(TOOL_ENDPOINTS)

    def test_tools_have_descriptions_and_schemas(self, client):
        for tool in rpc(client, "tools/list")["result"]["tools"]:
            assert tool["description"], tool["name"]
            assert tool["inputSchema"]["type"] == "object"

    def test_search_tool_exposes_the_filter_parameters(self, client):
        tools = {t["name"]: t for t in rpc(client, "tools/list")["result"]["tools"]}
        props = tools["search"]["inputSchema"]["properties"]
        assert {"source", "q", "limit", "offset", "area", "feature", "bbox", "tag"} <= set(props)


class TestTools:
    def test_sources(self, client):
        out = call_tool(client, "sources", {})
        assert [s["name"] for s in out["payload"]["sources"]] == ["jawiki"]

    def test_search(self, client):
        out = call_tool(client, "search", {"source": "jawiki", "q": "浅草寺"})
        assert out["payload"]["mode"] == "fts"
        assert [r["title"] for r in out["payload"]["results"]] == ["浅草寺"]

    def test_doc_truncates_body_by_default(self, client):
        from app.mcp_server import MCP_DOC_MAX_CHARS

        out = call_tool(client, "doc", {"source": "jawiki", "title": "東京都"})
        assert out["payload"]["title"] == "東京都"
        # REST の既定は無制限だが、MCP はコンテキストに直接載るので既定で切る
        assert len(out["payload"]["body"]) <= MCP_DOC_MAX_CHARS

    def test_filter_by_tag(self, client):
        out = call_tool(client, "filter", {"source": "jawiki", "tag": "日本の都道府県"})
        assert out["payload"]["total"] == 2

    def test_tags(self, client):
        out = call_tool(client, "tags", {"source": "jawiki", "prefix": "日本の"})
        assert {t["tag"] for t in out["payload"]["tags"]} >= {"日本の山", "日本の鉄道"}

    def test_titles_and_links(self, client):
        titles = call_tool(client, "titles", {"source": "jawiki", "prefix": "浅草"})
        assert [t["title"] for t in titles["payload"]["titles"]] == ["浅草寺"]
        links = call_tool(client, "links", {"source": "jawiki", "title": "浅草寺"})
        assert "雷門" in links["payload"]["links"]


class TestErrors:
    """HTTPException の detail を握り潰さずツールエラーとして返すこと。

    404 の候補一覧や 409 の移行案内は、モデルが次の手を決めるのに要る情報なので、
    「エラーになりました」だけを返すと使い物にならない。
    """

    def test_unknown_source_reports_available_sources(self, client):
        out = call_tool(client, "search", {"source": "nosuch", "q": "x"})
        assert out["isError"] is True
        assert "unknown source" in out["payload"]["error"]
        assert out["payload"]["sources"] == ["jawiki"]

    def test_missing_doc_reports_candidates(self, client):
        out = call_tool(client, "doc", {"source": "jawiki", "title": "浅草"})
        assert out["isError"] is True
        assert "浅草寺" in out["payload"]["candidates"]

    def test_filter_without_condition_is_rejected(self, client):
        out = call_tool(client, "filter", {"source": "jawiki"})
        assert out["isError"] is True
        assert "at least one of" in out["payload"]["error"]


class TestStaysInSyncWithRest:
    """MCP は REST エンドポイント関数をそのまま呼ぶ薄いラッパである、という前提の担保。

    FastAPI のエンドポイントは既定値が `Query(...)` オブジェクトなので、Python から
    直接呼ぶときに引数を 1 つでも渡し忘れると、値として Query インスタンスが入り込む
    (`if tag:` が常に真になる等、例外にならず静かに壊れる)。REST 側にパラメータが
    増えたらこのテストが落ちるので、MCP 側の追従漏れに気づける。
    """

    @pytest.mark.parametrize("tool", sorted(TOOL_ENDPOINTS))
    def test_every_endpoint_parameter_is_passed(self, client, tool, monkeypatch):
        from app import main as api

        endpoint_name, arguments = TOOL_ENDPOINTS[tool]
        endpoint = getattr(api, endpoint_name)
        expected = set(inspect.signature(endpoint).parameters)

        passed: dict = {}

        def recorder(**kwargs):
            passed.update(kwargs)
            return {}

        monkeypatch.setattr(api, endpoint_name, recorder)
        call_tool(client, tool, arguments)

        missing = expected - set(passed)
        assert not missing, (
            f"MCP ツール {tool} が {endpoint_name} の引数 {sorted(missing)} を渡していない"
            "(渡し忘れると Query オブジェクトが値として入る)"
        )
        assert not set(passed) - expected

    def test_query_defaults_never_leak_into_endpoints(self, client, monkeypatch):
        """渡された値が Query オブジェクトでない(= 実値である)ことも確かめる。"""
        from fastapi import params

        from app import main as api

        seen: dict = {}

        def recorder(**kwargs):
            seen.update(kwargs)
            return {}

        monkeypatch.setattr(api, "search", recorder)
        call_tool(client, "search", {"source": "jawiki", "q": "東京"})
        leaked = [k for k, v in seen.items() if isinstance(v, params.Query)]
        assert not leaked, f"Query の既定値が値として渡っている: {leaked}"


class TestTheBridgeCannotAskForMore:
    """**Chiezo が絵を頼んだ相手に、絵を頼む道具を渡さない。**

    渡していた頃は、1 枚頼んだだけで頼まれた側が 3 本を積んだ —— 依頼文を英語に
    言い換えて別の相手へ 2 本、こちらの依頼文をそのまま 1 本。どれも組名が無く、
    サイズだけがこちらの指定を引き継いでいた。枠を余計に食ううえ、頼まれた側が
    描く前に別の生成を待つので時間も伸びる。

    **塞ぐ手立ては接続先しか無い。** 道具を名前で絞れるのは claude だけで、
    codex と antigravity は `mcp add chiezo --url` で丸ごと繋がる。
    """

    def test_the_bridge_endpoint_is_mounted_and_answers(self, client):
        """**`/mcp` より先にマウントする**(後にすると `/mcp` が配下ごと拾う)。"""
        knowledge = {
            t["name"] for t in
            rpc_at(client, "/mcp/knowledge/", "tools/list")["result"]["tools"]
        }
        assert "search" in knowledge and "doc" in knowledge, "知識は引けること"

    def test_reading_tools_say_they_only_read(self, client):
        """**読むだけの道具にはその印を付ける。**

        付けないと、相手は「書き込むかもしれない道具」として確認を出そうとする。
        対話の無い実行では確認を出せないので、そのまま断られる —— 実測
        (Codex CLI 0.154.0)では繋がっているのに 1 件も引けず、
        `MCP tool call requires approval, but approval policy is never` を残して
        「道具は無い」と答えて終わった。応答は普通に返るので気づきにくい。
        """
        tools = {
            t["name"]: t for t in
            rpc_at(client, "/mcp/knowledge/", "tools/list")["result"]["tools"]
        }
        for name in ("sources", "search", "doc", "filter", "tags", "titles", "links"):
            assert tools[name]["annotations"]["readOnlyHint"] is True, name

    def test_every_tool_on_this_endpoint_only_reads(self, client):
        """**この口に出るものは全部、読むだけ。**

        1 つでも書き込む道具が混じれば、それは口の取り違え(生成の道具を出さないのが
        この口の役目)。印の付け忘れもここで落ちる。
        """
        tools = rpc_at(client, "/mcp/knowledge/", "tools/list")["result"]["tools"]
        writers = [t["name"] for t in tools
                   if not (t.get("annotations") or {}).get("readOnlyHint")]
        assert writers == [], writers

    def test_the_bridge_endpoint_offers_no_way_to_write(self, monkeypatch):
        """**短期記憶へ書く道具も渡さない。**

        比べるのは短期記憶が有効な面(無効だと、どちらの口にも出ないので何も守れない
        —— 上の「全部読むだけ」の検査は、まさにその状態を見ていた)。

        あの口に繋ぐのは Chiezo 自身が動かしている CLI で、**集める回や答える回が
        無人で書けると、人が覚えさせたものと機械が書いたものが同じ置き場で混ざる**。
        読むほう(recall)は残す —— 覚えたことを踏まえて集めさせたい場面はある。
        """
        import anyio

        from app import mcp_server, notes
        from app.main import app

        monkeypatch.setattr(notes, "is_enabled", lambda: True)

        async def names_of(with_writes: bool) -> set[str]:
            mcp = mcp_server.build_mcp(app, with_media=False, with_writes=with_writes)
            return {t.name for t in await mcp.list_tools()}

        full = anyio.run(names_of, True)
        bridge = anyio.run(names_of, False)
        writers = {"remember", "update", "forget"}
        assert writers <= full, "前提: 普通の口には書く道具がある"
        assert not (writers & bridge), f"ブリッジに渡ってはいけない: {writers & bridge}"
        assert "recall" in bridge, "読むほうは残すこと"

    def test_the_bridge_endpoint_offers_no_way_to_generate(self, monkeypatch):
        """作る道具が出ている状態で比べる(置き場が無いと、どちらの口にも出ない)。"""
        import anyio

        from app import mcp_server, media
        from app.main import app

        monkeypatch.setattr(media, "tools_enabled", lambda: True)

        async def names_of(with_media: bool) -> set[str]:
            mcp = mcp_server.build_mcp(app, with_media=with_media)
            return {t.name for t in await mcp.list_tools()}

        full = anyio.run(names_of, True)
        bridge = anyio.run(names_of, False)
        makers = {n for n in full if n.endswith("_generate")}
        assert makers, "前提: 普通の口には作る道具がある"
        assert not (makers & bridge), f"ブリッジに渡ってはいけない: {makers & bridge}"
        assert "search" in bridge, "知識は引けること"


class TestTheToolsRefuseTheCliItDrives:
    """**道具の口でも、Chiezo が動かしている CLI からの生成依頼を断る。**

    REST の口は接続元の住所を見て断っているが(`main._refuse_bridge_for`)、
    **MCP の道具はその検査を通らない** —— 道具は REST の関数を直に呼ぶので、
    本物のリクエストの無い器を渡しているため。**ブリッジが知識の口ではなく
    `/mcp` に繋がっていると、そこから丸ごと頼み返せた**(実際の配備でそうなっていた:
    `agy mcp list` の登録先が `http://chiezo-app:7010/mcp`)。

    接続先を直すのが第一だが、**入口でも断つ** —— 設定を 1 か所間違えただけで
    ループが戻るのでは、守りとして弱い。
    """

    @pytest.fixture()
    def media_client(self, built_data_dir, monkeypatch, tmp_path):
        """作る道具が出ている口(置き場が要る)。"""
        monkeypatch.setenv("CHIEZO_DATA_DIR", str(built_data_dir))
        monkeypatch.setenv("CHIEZO_STATE_DIR", str(tmp_path / "state"))
        from app.main import app

        with TestClient(app) as c:
            yield c

    @pytest.fixture()
    def as_bridge(self, monkeypatch):
        from app import media

        monkeypatch.setattr(media, "bridge_addresses", lambda: {"testclient": "antigravity"})

    MAKERS = (
        ("image_generate", {"prompt": "猫", "backend": "comfyui"}),
        ("audio_generate", {"prompt": "拍手", "backend": "elevenlabs"}),
        ("video_generate", {"prompt": "波", "backend": "elevenlabs"}),
        ("speech_generate", {"text": "こんにちは", "backend": "elevenlabs"}),
        ("text_generate", {"prompt": "あらすじ", "backend": "codex"}),
        ("transcribe", {"url": "http://x.test/a.mp3", "backend": "elevenlabs"}),
    )

    def test_every_way_of_making_something_is_refused(self, media_client, as_bridge):
        for name, arguments in self.MAKERS:
            out = call_tool(media_client, name, arguments)
            assert out["isError"], f"{name} が通ってしまった"
            assert "AI への依頼" in json.dumps(out["payload"], ensure_ascii=False), name

    def test_reading_is_still_allowed(self, media_client, as_bridge):
        """ブリッジの値打ちは「Chiezo の知識を引かせる」ことなので、読む道具は通す。"""
        out = call_tool(media_client, "search", {"source": "jawiki", "q": "東京"})
        assert not out["isError"]

    WRITERS = (
        ("remember", {"text": "覚えさせようとした"}),
        ("update", {"doc_id": 1, "text": "書き換えようとした"}),
        ("forget", {"doc_id": 1}),
    )

    def test_memory_writes_are_refused(self, built_data_dir, monkeypatch, tmp_path, as_bridge):
        """短期記憶へ書く道具も、ブリッジからは断る。REST の口は入口の中間層が断るが、
        道具は REST の関数を直に呼ぶのでその検査を通らない。"""
        # 記憶の道具は置き場があるときだけ出る
        monkeypatch.setenv("CHIEZO_DATA_DIR", str(built_data_dir))
        monkeypatch.setenv("CHIEZO_NOTES_DIR", str(tmp_path / "notes"))
        (tmp_path / "notes").mkdir()
        from app.main import app

        with TestClient(app) as notes_client:
            for name, arguments in self.WRITERS:
                out = call_tool(notes_client, name, arguments)
                assert out["isError"], f"{name} が通ってしまった"
                assert "CLI からは使えません" in json.dumps(
                    out["payload"], ensure_ascii=False
                ), name
            # 読むほうは通る
            assert not call_tool(notes_client, "recall", {})["isError"]


    def test_everyone_else_is_let_through(self, media_client, monkeypatch):
        """ブリッジでない相手は今までどおり。断るのは入口だけで、道具は取り上げない。"""
        from app import media

        monkeypatch.setattr(media, "bridge_addresses", dict)
        out = call_tool(media_client, "image_generate", {"prompt": "猫", "backend": "comfyui"})
        assert "AI への依頼" not in json.dumps(out["payload"], ensure_ascii=False)

