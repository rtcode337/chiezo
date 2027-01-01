"""API エンドポイントのテスト(フィクスチャ DB 使用)。"""
import re
import time
from datetime import UTC, datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main
from app.known_sources import KNOWN_SOURCES
from app.views import admin


@pytest.fixture(scope="module")
def client(built_data_dir, monkeypatch_module):
    monkeypatch_module.setenv("CHIEZO_DATA_DIR", str(built_data_dir))
    from app.main import app

    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def monkeypatch_module():
    mp = pytest.MonkeyPatch()
    yield mp
    mp.undo()


class TestHealthAndSources:
    def test_healthz(self, client):
        res = client.get("/healthz")
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "ok"
        assert body["sources"]["jawiki"]["docs"] == 11
        assert body["sources"]["jawiki"]["dump_date"] == "20260701"

    def test_sources(self, client):
        res = client.get("/v1/sources")
        assert res.status_code == 200
        (src,) = res.json()["sources"]
        assert src["name"] == "jawiki"
        assert src["kind"] == "wikipedia"
        assert src["lang"] == "ja"
        assert src["docs"] == 11

    def test_unknown_source_returns_404_with_source_list(self, client):
        res = client.get("/v1/nosuch/search", params={"q": "東京都"})
        assert res.status_code == 404
        body = res.json()
        assert "unknown source" in body["error"]
        assert body["sources"] == ["jawiki"]


class TestSearch:
    def test_fts_search(self, client):
        res = client.get("/v1/jawiki/search", params={"q": "仲見世通り"})
        assert res.status_code == 200
        body = res.json()
        assert body["mode"] == "fts"
        assert body["source"] == "jawiki"
        titles = [r["title"] for r in body["results"]]
        assert titles == ["浅草寺"]
        assert "仲見世通り" in body["results"][0]["snippet"]

    def test_multi_term_and_search(self, client):
        # 「歴史」(2文字) は trigram 不可のため除外され「浅草寺」で検索される
        res = client.get("/v1/jawiki/search", params={"q": "浅草寺 歴史"})
        body = res.json()
        assert body["mode"] == "fts"
        assert [r["title"] for r in body["results"]] == ["浅草寺"]

    def test_short_query_falls_back_to_title_prefix(self, client):
        res = client.get("/v1/jawiki/search", params={"q": "犬"})
        assert res.status_code == 200
        body = res.json()
        assert body["mode"] == "title_prefix"
        assert [r["title"] for r in body["results"]] == ["犬"]

    def test_limit_and_offset(self, client):
        all_res = client.get("/v1/jawiki/search", params={"q": "である", "limit": 50}).json()
        assert len(all_res["results"]) > 2
        page = client.get(
            "/v1/jawiki/search", params={"q": "である", "limit": 2, "offset": 1}
        ).json()
        assert len(page["results"]) == 2
        assert page["results"][0] == all_res["results"][1]

    def test_limit_over_max_rejected(self, client):
        res = client.get("/v1/jawiki/search", params={"q": "東京都", "limit": 51})
        assert res.status_code == 422

    def test_exact_title_survives_a_full_candidate_pool(self, client, monkeypatch):
        """候補の絞り込み(bm25 上位 N 件)から漏れても、タイトル完全一致は出てくる。

        本番では「東京都」のような語が 17 万件に当たり、関連度の上位だけを候補に
        するので、記事「東京都」がそこに入る保証はない。索引から直接拾う経路が
        効いていることを、候補を 1 件に絞り切って確かめる。
        """

        for name in ("SEARCH_POOL_MIN", "SEARCH_POOL_FACTOR", "SEARCH_POOL_MAX"):
            monkeypatch.setattr(main, name, 1)
        res = client.get("/v1/jawiki/search", params={"q": "東京都", "limit": 5})
        assert res.status_code == 200
        assert res.json()["results"][0]["title"] == "東京都"

    def test_candidate_pool_matches_the_unpooled_ranking(self, client, monkeypatch):
        """候補が該当件数以上あるとき(= 通常の検索)の並びは絞り込み前と同じ。"""

        params = {"q": "である", "limit": 50}
        full = client.get("/v1/jawiki/search", params=params).json()
        monkeypatch.setattr(main, "SEARCH_POOL_MIN", 10**6)
        assert client.get("/v1/jawiki/search", params=params).json() == full
        assert len(full["results"]) > 1, full

    def test_quote_injection_is_escaped(self, client):
        res = client.get("/v1/jawiki/search", params={"q": '寺院" OR x'})
        assert res.status_code == 200
        assert res.json()["mode"] == "fts"


class TestDoc:
    def test_default_fields(self, client):
        res = client.get("/v1/jawiki/doc", params={"title": "浅草寺"})
        assert res.status_code == 200
        body = res.json()
        assert sorted(body) == sorted(["title", "opening", "body", "tags", "updated_at"])
        assert body["title"] == "浅草寺"
        assert body["tags"] == ["東京都の寺", "台東区"]

    def test_alias_resolution(self, client):
        res = client.get("/v1/jawiki/doc", params={"title": "金龍山浅草寺"})
        assert res.status_code == 200
        assert res.json()["title"] == "浅草寺"

    def test_not_found_returns_candidates(self, client):
        res = client.get("/v1/jawiki/doc", params={"title": "浅草"})
        assert res.status_code == 404
        body = res.json()
        assert "not found" in body["error"]
        assert "浅草寺" in body["candidates"]

    def test_fields_filter(self, client):
        res = client.get(
            "/v1/jawiki/doc", params={"title": "東京都", "fields": "title,opening,tags"}
        )
        body = res.json()
        assert sorted(body) == ["opening", "tags", "title"]

    def test_unknown_field_rejected(self, client):
        res = client.get("/v1/jawiki/doc", params={"title": "東京都", "fields": "title,bogus"})
        assert res.status_code == 400
        assert "bogus" in res.json()["error"]

    def test_max_chars_truncates_body(self, client):
        res = client.get(
            "/v1/jawiki/doc", params={"title": "東京都", "fields": "body", "max_chars": 10}
        )
        assert len(res.json()["body"]) == 10

    def test_doc_by_id(self, client):
        res = client.get("/v1/jawiki/doc/2", params={"fields": "doc_id,title"})
        assert res.status_code == 200
        assert res.json() == {"doc_id": 2, "title": "浅草寺"}

    def test_doc_by_id_not_found(self, client):
        res = client.get("/v1/jawiki/doc/424242")
        assert res.status_code == 404


class TestExactTitleFirst:
    """タイトルが検索語と完全一致する文書を最上位に出すこと。

    bm25 は「その語をよく含む文書」を上げるが、「その語そのものを説明している文書」は
    特別扱いしない。本番データでも `京都` の検索で京都市・近鉄京都線が上に来て、
    記事「京都」は 5 位以内に入らなかった(長い記事ほど長さ正規化で不利になる)。
    """

    def test_exact_title_outranks_a_better_bm25_match(self, client):
        # 「東京都」は本文で東京都に触れる他の記事より bm25 が高いとは限らないが、
        # 同名の記事がある以上それが答え
        res = client.get("/v1/jawiki/search", params={"q": "東京都", "limit": 10})
        titles = [r["title"] for r in res.json()["results"]]
        assert len(titles) > 1
        assert titles[0] == "東京都"

    def test_exact_title_wins_in_the_title_prefix_fallback_too(self, tmp_path, built_data_dir):
        """3 文字未満はタイトル前方一致に落ちる別経路。ここでも完全一致が先頭。

        この経路は rank_score 降順で並ぶので、完全一致段が無いと「日本」より人気な
        「日本橋」が先に来てしまう。前方一致は docs だけを見る(FTS を使わない)ので、
        検証用の 1 件は docs へ直接入れれば足りる。
        """
        import shutil
        import sqlite3

        from fastapi.testclient import TestClient

        data_dir = tmp_path / "prefix"
        data_dir.mkdir()
        db_path = data_dir / "jawiki.db"
        shutil.copy(built_data_dir / "jawiki.db", db_path)
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO docs (doc_id, title, opening, rank_score)"
            " VALUES (9001, '日本橋', 'にほんばし', 1.0)"
        )
        conn.execute("UPDATE docs SET rank_score = 0.1 WHERE title = '日本'")
        conn.commit()
        conn.close()

        mp = pytest.MonkeyPatch()
        mp.setenv("CHIEZO_DATA_DIR", str(data_dir))
        try:
            from app.main import app

            with TestClient(app) as c:
                body = c.get("/v1/jawiki/search", params={"q": "日本"}).json()
            assert body["mode"] == "title_prefix"
            titles = [r["title"] for r in body["results"]]
            assert titles == ["日本", "日本橋"], "完全一致が人気度より先に来ていない"
        finally:
            mp.undo()

    def test_no_exact_match_leaves_the_order_alone(self, client):
        """完全一致が無いクエリでは何も起きない(関連度と人気度だけで決まる)。"""
        res = client.get("/v1/jawiki/search", params={"q": "である"})
        titles = [r["title"] for r in res.json()["results"]]
        assert titles and "である" not in titles

    def test_whitespace_around_the_query_is_ignored(self, client):
        res = client.get("/v1/jawiki/search", params={"q": "  東京都  "})
        assert next(r["title"] for r in res.json()["results"]) == "東京都"

    def test_browse_html_uses_the_same_order(self, client):
        html = client.get("/search/jawiki/", params={"q": "東京都"}).text
        rows = [line for line in html.splitlines() if "/search/jawiki/doc/" in line]
        assert rows and "東京都" in rows[0]


class TestPopularityRanking:
    """検索の並びに rank_score(0〜1 の知名度)を混ぜること。

    bm25 だけだと、2 文字語のように数千件ヒットする問い合わせで有名な記事が埋もれる。
    一方で rank_score をそのまま信じると古い DB(geonames は人口の生値が入っている)で
    並びが壊れるので、0〜1 に丸めてから使う。その両方をここで固定する。
    """

    @pytest.fixture()
    def ranked_client(self, tmp_path, built_data_dir):
        """同点になりやすい 2 文書の rank_score だけを差し替えたクライアント。"""
        import shutil
        import sqlite3

        from fastapi.testclient import TestClient

        data_dir = tmp_path / "ranked"
        data_dir.mkdir()
        db_path = data_dir / "jawiki.db"
        shutil.copy(built_data_dir / "jawiki.db", db_path)

        mp = pytest.MonkeyPatch()
        mp.setenv("CHIEZO_DATA_DIR", str(data_dir))
        try:
            from app.main import app

            def with_scores(scores: dict[str, float]):
                conn = sqlite3.connect(db_path)
                conn.execute("UPDATE docs SET rank_score = 0")
                for title, score in scores.items():
                    conn.execute(
                        "UPDATE docs SET rank_score = ? WHERE title = ?", (score, title)
                    )
                conn.commit()
                conn.close()
                return TestClient(app)

            yield with_scores
        finally:
            mp.undo()

    def titles_for(self, client, q: str) -> list[str]:
        return [r["title"] for r in client.get(
            "/v1/jawiki/search", params={"q": q, "limit": 10}
        ).json()["results"]]

    def test_popular_doc_outranks_equally_relevant_one(self, ranked_client):
        with ranked_client({}) as c:
            baseline = self.titles_for(c, "である")
        assert len(baseline) > 1
        underdog = baseline[-1]  # 素の bm25 では最下位の記事

        with ranked_client({underdog: 1.0}) as c:
            boosted = self.titles_for(c, "である")
        assert boosted.index(underdog) < baseline.index(underdog), (
            f"{underdog} が人気度で上がっていない: {baseline} -> {boosted}"
        )

    def test_out_of_range_rank_score_is_clamped(self, ranked_client):
        """geonames の古い DB は rank_score に人口の生値(数千万)が入っている。

        丸めずに使うとその 1 列だけで並びが決まるので、0〜1 に丸めていることを確かめる。
        丸めた結果は全件同じ倍率になり、並びは bm25 のみのときと一致する。
        """
        with ranked_client({}) as c:
            baseline = self.titles_for(c, "である")
        with ranked_client(dict.fromkeys(baseline, 30000000.0)) as c:
            clamped = self.titles_for(c, "である")
        assert clamped == baseline

    def test_negative_rank_score_does_not_flip_the_order(self, ranked_client):
        with ranked_client({}) as c:
            baseline = self.titles_for(c, "である")
        with ranked_client({baseline[0]: -5.0}) as c:
            assert self.titles_for(c, "である") == baseline


class TestTagFilter:
    """タグ(Wikipedia のカテゴリ)での絞り込み。

    全文検索で本文の "Category:" 行を拾う代用は、ソートキー付きのカテゴリ
    (`[[Category:日本の小説家|なつめ そうせき]]`)を取りこぼす。tags 経由なら引ける、
    というのがこの機能の存在理由なので、その対比もここで固定しておく。
    """

    def test_filter_by_tag(self, client):
        res = client.get("/v1/jawiki/filter", params={"tag": "日本の都道府県"})
        assert res.status_code == 200
        body = res.json()
        assert body["total"] == 2
        assert sorted(r["title"] for r in body["results"]) == ["大阪府", "東京都"]

    def test_filter_by_tag_finds_articles_full_text_search_misses(self, client):
        # カテゴリ列挙を全文検索で代用する方法(本文の "Category:" 行を引く)。
        # ソートキーが無い記事は引けるが……
        hit = client.get("/v1/jawiki/search", params={"q": "Category:東京都の寺"})
        assert [r["title"] for r in hit.json()["results"]] == ["浅草寺"]
        # ソートキー付きの記事は本文にカテゴリ名が残らないので引けない
        miss = client.get("/v1/jawiki/search", params={"q": "Category:日本の小説家"})
        assert miss.json()["results"] == []

        res = client.get("/v1/jawiki/filter", params={"tag": "日本の小説家"})
        assert res.status_code == 200
        assert [r["title"] for r in res.json()["results"]] == ["夏目漱石"]

    def test_filter_by_multiple_tags_is_or(self, client):
        res = client.get("/v1/jawiki/filter", params={"tag": "台東区,世界遺産"})
        assert res.status_code == 200
        assert sorted(r["title"] for r in res.json()["results"]) == ["富士山", "浅草寺"]

    def test_filter_by_unknown_tag_is_empty(self, client):
        res = client.get("/v1/jawiki/filter", params={"tag": "存在しないカテゴリ"})
        assert res.status_code == 200
        assert res.json() == {
            "source": "jawiki", "total": 0, "limit": 50, "offset": 0, "results": []
        }

    def test_filter_tag_pagination_and_fields(self, client):
        res = client.get(
            "/v1/jawiki/filter",
            params={"tag": "日本の都道府県", "fields": "title,tags", "limit": 1},
        )
        (row,) = res.json()["results"]
        assert sorted(row) == ["tags", "title"]
        assert "日本の都道府県" in row["tags"]
        assert res.json()["total"] == 2  # limit を絞っても総数は返る

    def test_search_can_be_narrowed_by_tag(self, client):
        params = {"q": "である"}  # FTS 経路
        assert len(client.get("/v1/jawiki/search", params=params).json()["results"]) > 1
        res = client.get("/v1/jawiki/search", params={**params, "tag": "近畿地方"})
        assert [r["title"] for r in res.json()["results"]] == ["大阪府"]

    def test_short_query_title_prefix_fallback_honors_tag(self, client):
        # 3 文字未満はタイトル前方一致へ落ちる別経路。ここでも tag が効く
        params = {"q": "大阪"}
        assert client.get("/v1/jawiki/search", params=params).json()["mode"] == "title_prefix"
        hit = client.get("/v1/jawiki/search", params={**params, "tag": "近畿地方"})
        assert [r["title"] for r in hit.json()["results"]] == ["大阪府"]
        miss = client.get("/v1/jawiki/search", params={**params, "tag": "関東地方"})
        assert miss.json()["results"] == []

    def test_doc_can_be_narrowed_by_tag(self, client):
        assert client.get(
            "/v1/jawiki/doc", params={"title": "大阪府", "tag": "近畿地方", "fields": "title"}
        ).json() == {"title": "大阪府"}
        # タグが一致しなければ 404(同名の別文書を掴まないための絞り込み)
        res = client.get("/v1/jawiki/doc", params={"title": "大阪府", "tag": "関東地方"})
        assert res.status_code == 404

    def test_tags_lists_names_with_doc_counts(self, client):
        res = client.get("/v1/jawiki/tags", params={"limit": 3})
        assert res.status_code == 200
        tags = res.json()["tags"]
        assert tags[0] == {"tag": "日本の都道府県", "docs": 2}  # 文書数の多い順
        assert len(tags) == 3

    def test_tags_prefix_and_contains(self, client):
        by_prefix = client.get("/v1/jawiki/tags", params={"prefix": "日本の"}).json()["tags"]
        assert {t["tag"] for t in by_prefix} == {"日本の都道府県", "日本の合戦", "日本の山",
                                                 "日本の小説家", "日本の鉄道"}
        by_contains = client.get("/v1/jawiki/tags", params={"contains": "地方"}).json()["tags"]
        assert {t["tag"] for t in by_contains} == {"関東地方", "近畿地方"}

    def test_tags_like_wildcards_escaped(self, client):
        assert client.get("/v1/jawiki/tags", params={"prefix": "%"}).json()["tags"] == []
        assert client.get("/v1/jawiki/tags", params={"contains": "%"}).json()["tags"] == []

    def test_browse_doc_links_tags_to_tag_listing(self, client):
        res = client.get("/search/jawiki/doc/1")
        assert 'href="/search/jawiki/?tag=%E9%96%A2%E6%9D%B1%E5%9C%B0%E6%96%B9"' in res.text
        listing = client.get("/search/jawiki/", params={"tag": "日本の都道府県"})
        assert "大阪府" in listing.text and "東京都" in listing.text


class TestTheSqlWindow:
    """SQL で直に引く口(`POST /v1/{source}/query`)。

    **search / filter では数えられないこと**(タグの共起・期間ごとの件数・上位 N)の
    ための口。読むだけで、書き換える道は開けない。
    """

    def test_it_reads(self, client):
        body = client.post(
            "/v1/jawiki/query",
            json={"sql": "SELECT title FROM docs ORDER BY doc_id", "limit": 2},
        ).json()

        assert body["columns"] == ["title"]
        assert len(body["rows"]) == 2

    def test_it_counts_what_the_other_doors_cannot(self, client):
        """タグの共起 —— これが引けないと、引く側が全件を持ち帰って自分で数えることになる。"""
        body = client.post("/v1/jawiki/query", json={"sql": (
            "SELECT a.tag AS x, b.tag AS y, COUNT(*) AS c FROM doc_tags a"
            " JOIN doc_tags b ON a.doc_id = b.doc_id AND a.tag < b.tag"
            " GROUP BY x, y ORDER BY c DESC"
        )}).json()

        assert body["columns"] == ["x", "y", "c"]

    def test_limit_is_put_on_even_when_forgotten(self, client):
        """忘れると全件が文字列になって返る。"""
        body = client.post("/v1/jawiki/query", json={"sql": "SELECT doc_id FROM docs", "limit": 1}).json()

        assert len(body["rows"]) == 1
        assert body["truncated"] is True

    def test_writing_is_refused(self, client):
        for sql in ("DELETE FROM docs", "UPDATE docs SET title = 'x'", "INSERT INTO docs DEFAULT VALUES"):
            assert client.post("/v1/jawiki/query", json={"sql": sql}).status_code == 400, sql

    def test_attaching_another_file_is_refused(self, client):
        """読み取り専用でも別のファイルは足せる —— ソースでない DB を開かせない。"""
        assert client.post(
            "/v1/jawiki/query", json={"sql": "ATTACH '/state/settings.db' AS s"}
        ).status_code == 400

    def test_only_one_statement(self, client):
        """前半で条件を作って後半で別のことをする書き方を通さない。"""
        assert client.post(
            "/v1/jawiki/query", json={"sql": "SELECT 1; DROP TABLE docs"}
        ).status_code == 400

    def test_a_mistake_comes_back_as_it_is(self, client):
        """握り潰すと、列名が違うのか表が無いのかを確かめようがない(AI はこれを読んで直す)。"""
        body = client.post("/v1/jawiki/query", json={"sql": "SELECT nope FROM docs"})

        assert body.status_code == 400
        assert "nope" in str(body.json())

    def test_an_unknown_source_is_not_found(self, client):
        assert client.post("/v1/nosuch/query", json={"sql": "SELECT 1"}).status_code == 404


class TestTitlesLinksRandom:
    def test_titles_prefix(self, client):
        res = client.get("/v1/jawiki/titles", params={"prefix": "浅草"})
        assert res.status_code == 200
        assert [t["title"] for t in res.json()["titles"]] == ["浅草寺"]

    def test_titles_like_wildcards_escaped(self, client):
        res = client.get("/v1/jawiki/titles", params={"prefix": "%"})
        assert res.status_code == 200
        assert res.json()["titles"] == []


class TestTriggerCatalogCache:
    """chiezo-trigger のソースカタログのキャッシュ。

    大半はイメージに焼かれた静的な表だが、`CHIEZO_PLUGIN_SOURCES` のプラグインは
    ボリュームで実行時に足せるので、trigger を入れ替えるとカタログが増えることがある。
    永久にキャッシュすると、プラグインを足したのに管理画面へ出ないまま app の再起動を
    待つことになる。
    """

    @pytest.fixture(autouse=True)
    def _reset(self, monkeypatch):
        monkeypatch.setattr("app.views.admin._catalog_cache", None)
        monkeypatch.setattr("app.views.admin._catalog_fetched_at", None)
        monkeypatch.setattr("app.views.admin._catalog_failed_at", None)
        monkeypatch.setattr("app.views.admin.TRIGGER_URL", "http://chiezo-trigger:8080")

    def _stub(self, monkeypatch, payloads):
        """呼ばれるたびに次の応答を返す偽の trigger。呼ばれた回数も返す。"""
        calls = []

        def fake_get(url, timeout=None):
            calls.append(url)
            payload = payloads[min(len(calls) - 1, len(payloads) - 1)]
            if isinstance(payload, Exception):
                raise payload
            return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

        monkeypatch.setattr("app.views.admin.httpx.get", fake_get)
        return calls

    def test_serves_from_cache_within_ttl(self, monkeypatch):
        calls = self._stub(monkeypatch, [{"sources": {"a": {}}, "schema_version": 4}])
        assert admin._fetch_trigger_catalog() == {"a": {}}
        assert admin._fetch_trigger_catalog() == {"a": {}}
        assert len(calls) == 1

    def test_refetches_after_ttl(self, monkeypatch):
        """プラグインを差し込んだ trigger に入れ替えたら、期限切れで拾い直せること。"""
        calls = self._stub(
            monkeypatch,
            [{"sources": {"a": {}}}, {"sources": {"a": {}, "plugged_in": {"kind": "x"}}}],
        )
        assert admin._fetch_trigger_catalog() == {"a": {}}
        monkeypatch.setattr("app.views.admin._catalog_fetched_at", time.monotonic() - 10_000)
        assert "plugged_in" in admin._fetch_trigger_catalog()
        assert len(calls) == 2

    def test_ttl_zero_never_refetches(self, monkeypatch):
        """無期限にしたい運用向けの逃げ道(0 以下 = 取り直さない)。"""
        monkeypatch.setattr("app.views.admin.CATALOG_TTL_SECONDS", 0.0)
        calls = self._stub(monkeypatch, [{"sources": {"a": {}}}, {"sources": {"b": {}}}])
        assert admin._fetch_trigger_catalog() == {"a": {}}
        monkeypatch.setattr("app.views.admin._catalog_fetched_at", time.monotonic() - 10_000)
        assert admin._fetch_trigger_catalog() == {"a": {}}
        assert len(calls) == 1

    def test_keeps_stale_catalog_when_trigger_is_down(self, monkeypatch):
        """取り直しに失敗しても古いカタログを捨てない。

        捨てると控えの KNOWN_SOURCES に落ちて、trigger が一時的に落ちただけで
        管理画面から 545 件が消える。
        """
        self._stub(monkeypatch, [{"sources": {"a": {}}}, httpx.ConnectError("boom")])
        assert admin._fetch_trigger_catalog() == {"a": {}}
        monkeypatch.setattr("app.views.admin._catalog_fetched_at", time.monotonic() - 10_000)
        assert admin._fetch_trigger_catalog() == {"a": {}}
        assert admin.initializable_sources() == {"a": {}}

    def test_falls_back_to_known_sources_when_never_fetched(self, monkeypatch):
        self._stub(monkeypatch, [httpx.ConnectError("boom")])
        assert admin._fetch_trigger_catalog() is None
        assert admin.initializable_sources() is KNOWN_SOURCES


class TestAdminAndBrowse:
    def test_root_redirects_to_admin(self, client):
        # 転送先は玄関。**面を名指ししない** —— どの面を先に見たいかは人によるので、
        # まず全体の様子が読めるところへ置く
        res = client.get("/", follow_redirects=False)
        assert res.status_code in (302, 307)
        assert res.headers["location"] == "/admin"

    def test_apple_touch_icon_served_as_png(self, client):
        """iPhone の「ホーム画面に追加」用。iOS は data URI のファビコンを使わないため、
        PNG を固定パスで配信し、page_shell が <link rel="apple-touch-icon"> で参照する。"""
        res = client.get("/apple-touch-icon.png")
        assert res.status_code == 200
        assert res.headers["content-type"] == "image/png"
        assert res.content.startswith(b"\x89PNG\r\n\x1a\n")

    def test_pages_link_apple_touch_icon(self, client):
        res = client.get("/admin/memory")
        assert '<link rel="apple-touch-icon" href="/apple-touch-icon.png">' in res.text

    def test_admin_lists_registered_source(self, client):
        res = client.get("/admin/memory")
        assert res.status_code == 200
        assert "jawiki" in res.text

    def test_admin_lists_uninitialized_source(self, client):
        res = client.get("/admin/memory")
        assert res.status_code == 200
        assert "geonames" in res.text

    def test_admin_groups_osm_countries_into_one_row(self, client):
        """osm_<国> は 195 件あるので、一覧には出さず 1 行にまとめて国選択へ誘導する。"""
        res = client.get("/admin/memory")
        assert res.status_code == 200
        assert "osm_japan" not in res.text
        assert '<a href="/admin/osm">' in res.text

    def test_admin_osm_lists_countries(self, client):
        res = client.get("/admin/osm")
        assert res.status_code == 200
        assert "osm_japan" in res.text
        assert "日本" in res.text
        assert "asia/japan" in res.text

    def test_admin_osm_filters_by_query(self, client):
        res = client.get("/admin/osm", params={"q": "japan"})
        assert "osm_japan" in res.text
        res = client.get("/admin/osm", params={"q": "nosuchcountry"})
        assert "該当する国・地域がありません" in res.text

    def test_admin_osm_uses_trigger_catalog_when_available(self, client, monkeypatch):
        """国の一覧の正は ingest 側。chiezo-trigger から取れたらそちらを使う。"""
        catalog = {
            "osm_france": {
                "kind": "osm", "lang": "fr", "group": "osm", "slug": "france",
                "label": "フランス", "label_en": "France", "continent": "europe",
                "region": "europe/france", "pbf_bytes": 4_700_000_000,
                "memory_gb": 24.0, "node_index": "sparse_file_array",
            },
        }
        monkeypatch.setattr("app.views.admin._fetch_trigger_catalog", lambda: catalog)
        res = client.get("/admin/osm")
        assert "フランス" in res.text
        assert "4.7 GB" in res.text
        # RAM に載らない国はディスク索引が既定なので、要件は 2GiB として案内される
        assert "2 GiB(ディスク索引・低速。RAM 索引なら 24 GiB)" in res.text

    def test_admin_osm_marks_initialized_source(self, client, monkeypatch):
        """構築済みの国は初期化ボタンではなく件数リンクを出す。"""
        # フィクスチャで登録済みの jawiki を osm カタログに見立てる
        catalog = {
            "jawiki": {"kind": "osm", "group": "osm", "label": "構築済みの国", "continent": "asia"}
        }
        monkeypatch.setattr("app.views.admin._fetch_trigger_catalog", lambda: catalog)
        res = client.get("/admin/osm")
        assert "初期化済み" in res.text
        assert "初期化</button>" not in res.text

    def test_admin_groups_wikipedia_languages_into_one_row(self, client):
        """<lang>wiki は 348 件あるので、一覧には出さず 1 行にまとめて言語選択へ誘導する。"""
        res = client.get("/admin/memory")
        assert res.status_code == 200
        assert "enwiki" not in res.text
        assert '<a href="/admin/wikipedia">' in res.text

    def test_admin_wikipedia_lists_languages(self, client):
        res = client.get("/admin/wikipedia")
        assert res.status_code == 200
        assert "enwiki" in res.text
        assert "英語" in res.text
        # フィクスチャで構築済みの jawiki は初期化ボタンではなく件数リンクになる
        assert "初期化済み" in res.text

    def test_admin_wikipedia_filters_by_query(self, client):
        res = client.get("/admin/wikipedia", params={"q": "english"})
        assert "enwiki" in res.text
        res = client.get("/admin/wikipedia", params={"q": "nosuchlanguage"})
        assert "該当する言語がありません" in res.text

    def test_admin_wikipedia_uses_trigger_catalog_when_available(self, client, monkeypatch):
        """言語の一覧の正は ingest 側。chiezo-trigger から取れたらそちらを使う。"""
        catalog = {
            "dewiki": {
                "kind": "wikipedia", "lang": "de", "group": "wikipedia",
                "label": "ドイツ語", "label_en": "German", "autonym": "Deutsch",
                "articles": 3_138_349,
            },
        }
        monkeypatch.setattr("app.views.admin._fetch_trigger_catalog", lambda: catalog)
        res = client.get("/admin/wikipedia")
        assert "ドイツ語" in res.text
        assert "3,138,349" in res.text
        # 記事数の階層でグルーピングされる
        assert "100 万記事以上" in res.text

    def test_admin_init_without_trigger_configured(self, client):
        res = client.post("/admin/init/osm_japan")
        assert res.status_code == 503

    def test_admin_init_unknown_source(self, client, monkeypatch):
        monkeypatch.setattr("app.views.admin.TRIGGER_URL", "http://example.invalid")
        res = client.post("/admin/init/bogus")
        assert res.status_code == 404

    def test_admin_init_already_initialized(self, client, monkeypatch):
        monkeypatch.setattr("app.views.admin.TRIGGER_URL", "http://example.invalid")
        res = client.post("/admin/init/jawiki")
        assert res.status_code == 409

    def test_admin_shows_latest_schema_version(self, client):
        from app.registry import SUPPORTED_SCHEMA_VERSIONS

        res = client.get("/admin/memory")
        assert f"最新のスキーマバージョン: {max(SUPPORTED_SCHEMA_VERSIONS)}" in res.text

    def test_admin_marks_stale_schema_version(self, client, monkeypatch):
        """最新より古い DB の行には最新版への注意書きが付く(最新なら付かない)。

        app が読める版は最新だけなので、古く見えるのは取り込み側が先に版を
        上げたとき(trigger が返す最新のほうが大きい)。
        """
        from app.views import admin

        assert "(最新: 5)" not in client.get("/admin/memory").text
        monkeypatch.setattr(admin, "latest_schema_version", lambda: 5)
        assert "(最新: 5)" in client.get("/admin/memory").text

    def test_admin_shows_rebuild_button_for_registered_source(self, client):
        res = client.get("/admin/memory")
        assert 'action="/admin/rebuild/jawiki"' in res.text

    def test_admin_rebuild_without_trigger_configured(self, client):
        res = client.post("/admin/rebuild/jawiki")
        assert res.status_code == 503

    def test_admin_rebuild_unregistered_source(self, client, monkeypatch):
        """未登録ソースの再構築は断る(初期化は /admin/init 側の担当)。"""
        monkeypatch.setattr("app.views.admin.TRIGGER_URL", "http://example.invalid")
        res = client.post("/admin/rebuild/osm_japan")
        assert res.status_code == 404

    def test_admin_rebuild_proxies_to_trigger(self, client, monkeypatch):
        monkeypatch.setattr("app.views.admin.TRIGGER_URL", "http://trigger.internal")
        calls = []

        class FakeResponse:
            status_code = 202

            def json(self):
                return {"status": "started", "source": "jawiki"}

        def fake_post(url, timeout):
            calls.append(url)
            return FakeResponse()

        monkeypatch.setattr("app.views.admin.httpx.post", fake_post)
        res = client.post("/admin/rebuild/jawiki", follow_redirects=False)
        assert res.status_code == 303
        # **進み具合を見る状況の面へ連れていく**(取り込みの塊はそこにしか無い)
        assert res.headers["location"] == "/admin/status#job"
        assert calls == ["http://trigger.internal/run/jawiki"]


class TestWithoutTheTrigger:
    """chiezo-trigger は長期記憶へ書き込むときだけの相手で、居ない構成が普通にある。

    その状態でボタンが押せてしまうと、返るのは 502 だけで「なぜ動かないのか」が
    画面から読めない。押せなくしたうえで、読むだけなら動くことを画面に書く。
    """

    def test_buttons_are_disabled_when_it_is_not_configured(self, client, monkeypatch):
        monkeypatch.setattr("app.views.admin.TRIGGER_URL", None)
        html = client.get("/admin/memory").text
        assert '<button type="submit" disabled>再構築</button>' in html
        # 押せない理由は表の上の 1 行で言う(大きな断りの枠は出さない)
        assert "chiezo-trigger が立ち上がっていない場合、再構築と削除はできません。" in html
        assert "読むだけならこのままで動きます" not in html

    def test_buttons_are_disabled_when_it_is_unreachable(self, client, monkeypatch):
        monkeypatch.setattr("app.views.admin.TRIGGER_URL", "http://example.invalid")
        html = client.get("/admin/memory").text
        assert '<button type="submit" disabled>再構築</button>' in html
        # 押せない理由は表の上の 1 行で言う(大きな断りの枠は出さない)
        assert "chiezo-trigger が立ち上がっていない場合、再構築と削除はできません。" in html
        assert "読むだけならこのままで動きます" not in html

    def test_reading_still_works(self, client, monkeypatch):
        """検索も文書取得も trigger とは無関係に動くこと。"""
        monkeypatch.setattr("app.views.admin.TRIGGER_URL", None)
        assert client.get("/v1/jawiki/search", params={"q": "東京"}).status_code == 200
        assert client.get("/healthz").json()["status"] == "ok"


class TestClaudeConfig:
    """「いま設定を吐き出したら何が出るか」のプレビュー(管理画面)。"""

    def test_config_txt_returns_block(self, client):
        res = client.get("/admin/claude-config.txt")
        assert res.status_code == 200
        assert res.headers["content-type"].startswith("text/plain")
        text = res.text
        assert text.startswith("<!-- BEGIN chiezo (auto-generated) -->")
        assert text.rstrip().endswith("<!-- END chiezo -->")
        # 登録済みソースが例示コマンドとして載る
        assert "/v1/sources" in text, "一覧を引く手順が書かれていること"
        assert "/v1/<source>/search" in text

    def test_config_txt_steers_category_lookups_to_the_tag_filter(self, client):
        """カテゴリ列挙を本文の全文検索でやらせないための指示が載ること。

        これが無いと Claude は `search?q=Category:ラーメン店` のような代用に走り、
        ソートキー付きの記事(ラーメン二郎など)を黙って取りこぼす。
        """
        text = client.get("/admin/claude-config.txt").text
        assert "/v1/<source>/filter" in text
        assert "本文の全文検索で `Category:` 行を探してはいけない" in text
        assert "本文の全文検索で `Category:` 行を探してはいけない" in text
        assert "/v1/<source>/tags?limit=20" in text

    def test_config_txt_documents_the_links_pitfalls(self, client):
        """links の例示には、素直に使うと外す 3 点(出リンクのみ・重複・節付き)を添える。

        これが無いと「被リンクも取れる」前提の依頼を組み立てたり、`記事名#節名` を
        そのまま doc に渡して 404 を踏んだりする。
        """
        text = client.get("/admin/claude-config.txt").text
        assert "/v1/<source>/links" in text
        assert "出リンクのみ" in text
        assert "`#` の前で切ること" in text

    def test_config_txt_omits_doc_counts(self, client):
        """ソース名の括弧に文書数を書かないこと。

        取り込み・notes への書き込みのたびに変わる値で、ブロックを貼り替えない限り
        古い数字が残る。正確な件数は同じブロックが案内している `/v1/sources` で引ける。
        """
        text = client.get("/admin/claude-config.txt").text
        assert "`can`" in text
        assert re.search(r"\d+件", text) is None

    def test_config_footer_timestamp_is_jst(self, client):
        """生成時刻は人が読む行なので JST 表記(実行環境の TZ に依らせない)。"""
        from app import claude_config

        block = claude_config.build_block(
            {}, "http://example.test", now=datetime(2026, 8, 12, 14, 58, tzinfo=UTC)
        )
        assert "この一覧は 2026-08-12 23:58 JST 時点の" in block

    def test_config_mentions_media_tools_only_when_they_exist(self, client):
        """呼べない道具を勧めない。 MCP を登録していない環境や、絵も音も作れない
        サーバーに「image_generate を使え」と書いても、読んだ側は呼べない。"""
        from app import claude_config

        with_media = claude_config.build_block({}, "http://x.test", mcp=True, media=True)
        assert "mcp__chiezo__image_generate" in with_media
        assert "seed" in with_media   # 同じ絵を作り直す手がかりまで書く
        # 音も同じ節で案内する(絵だけ書いて音を書かないと、外のサービスを探しに行かれる)
        assert "mcp__chiezo__audio_generate" in with_media
        assert "sound=" in with_media

        assert "image_generate" not in claude_config.build_block(
            {}, "http://x.test", mcp=True, media=False
        )
        assert "audio_generate" not in claude_config.build_block(
            {}, "http://x.test", mcp=True, media=False
        )
        # MCP を登録していない環境では、道具の話そのものを出さない
        assert "image_generate" not in claude_config.build_block(
            {}, "http://x.test", mcp=False, media=True
        )

    def test_config_offers_to_split_the_work_with_other_ais(self, client):
        """手分けの節。 調べものが広いときに 1 人で抱えないよう、Chiezo 越しに
        頼める相手を ID つきで名指しする(呼ぶのは curl なので MCP は要らない)。"""
        from app import capabilities, claude_config

        usable = {"codex": {capabilities.CHAT}, "antigravity": {capabilities.CHAT}}
        block = claude_config.build_block({}, "http://x.test", usable=usable)

        assert "### 手分けして調べる" in block
        assert "Antigravity CLI(`antigravity`)" in block
        assert "Codex CLI(`codex`)" in block
        # 例示の curl は許可ルール(`curl -s "<base>/` の前方一致)に載る形で出す
        assert '- 頼む → `curl -s "http://x.test/v1/ai/complete"' in block
        # 枠を使い切っている相手を避けられるよう、見る先も書く
        assert "/v1/ai/usage" in block

    def test_config_stays_quiet_when_no_one_can_be_asked(self, client):
        """呼べない相手を勧めない。 話せる相手が 1 つも無い環境に
        「手分けして頼め」と書いても、読んだ側は投げ先が無い。"""
        from app import claude_config

        assert "手分けして調べる" not in claude_config.build_block({}, "http://x.test")
        assert "手分けして調べる" not in claude_config.build_block(
            {}, "http://x.test", usable={}
        )

    def test_the_block_does_not_name_the_backends(self):
        """**相手の名前は焼き込まない。** ソースと同じ理由 —— 相手を足したり止めたり
        するたびに古くなり、いない相手へ投げさせ、いる相手を使わせない。

        分類（絵・音・…）が使えること自体は書く。1 つも使えないなら節ごと出さない
        —— 勧められて呼んでから断られるのでは、読んだ側は何が悪いのか分からない。
        """
        from app import capabilities, claude_config

        usable = {"codex": {capabilities.IMAGE}}
        got = claude_config._who(usable, (capabilities.IMAGE, "画像"))
        assert "毎回一覧で確かめる" in got
        assert "codex" not in got and "Codex" not in got
        # 1 つも使えない分類は、そもそも書かない
        assert claude_config._who(usable, (capabilities.VIDEO, "動画")) == ""
        assert claude_config._who({}, (capabilities.IMAGE, "画像")) == ""

    def test_config_txt_base_url_is_derived_from_request(self, client):
        """curl 例のベース URL はアクセス元(プロトコル・ホスト名・ポート)から導出する。"""
        res = client.get("/admin/claude-config.txt")
        # TestClient のベースは http://testserver
        assert 'ベース URL: `http://testserver`' in res.text
        assert "http://testserver/v1/<source>/search" in res.text

    def test_config_txt_host_header_keeps_port(self, client):
        """Host ヘッダのポートが生成 URL に残る(非標準ポート公開)。"""
        res = client.get(
            "/admin/claude-config.txt", headers={"Host": "192.168.1.10:9000"}
        )
        assert 'ベース URL: `http://192.168.1.10:9000`' in res.text
        assert "http://192.168.1.10:9000/v1/<source>/search" in res.text

    def test_config_txt_honors_forwarded_headers(self, client, monkeypatch):
        """リバースプロキシ越しは X-Forwarded-Proto / X-Forwarded-Host を優先する。

        X-Forwarded-Host が無いプロキシでは Host ヘッダにフォールバックする
        (Host はポートを保持しているのでポートが落ちない)。
        名前(ドットを含む Host)で開くには、その名前を許しておく(DNS リバインディング対策)。
        """
        monkeypatch.setenv("CHIEZO_ALLOWED_HOSTS", "example.me")
        res = client.get(
            "/admin/claude-config.txt",
            headers={"X-Forwarded-Proto": "https", "Host": "example.me:8443"},
        )
        assert 'ベース URL: `https://example.me:8443`' in res.text

        res = client.get(
            "/admin/claude-config.txt",
            headers={
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "chiezo.example.me",
                "Host": "backend:9000",
            },
        )
        assert 'ベース URL: `https://chiezo.example.me`' in res.text

    def test_permissions_json_returns_allow_rules(self, client):

        res = client.get("/admin/claude-config.permissions.json")
        assert res.status_code == 200
        assert res.headers["content-type"].startswith("application/json")
        allow = res.json()["permissions"]["allow"]
        # Chiezo への curl 許可は -s/-sG × クォート有無の 4 本。ベース URL はアクセス元から導出
        assert allow == sorted(allow)
        assert "Bash(curl -s http://testserver/:*)" in allow
        assert 'Bash(curl -s "http://testserver/:*)' in allow
        assert "Bash(curl -sG http://testserver/:*)" in allow
        assert 'Bash(curl -sG "http://testserver/:*)' in allow
        assert len(allow) == 4

    def test_permissions_json_honors_forwarded_headers(self, client, monkeypatch):
        monkeypatch.setenv("CHIEZO_ALLOWED_HOSTS", "example.me")
        res = client.get(
            "/admin/claude-config.permissions.json",
            headers={"X-Forwarded-Proto": "https", "Host": "example.me:8443"},
        )
        allow = res.json()["permissions"]["allow"]
        assert "Bash(curl -s https://example.me:8443/:*)" in allow

    def test_config_txt_mentions_bulk_style_only_with_hook(self, client):
        """自動許可される書き方の指示は ?hook=1 のときだけ出す。

        フックは --with-hook を明示したときしか入らないので、既定の応答に
        「自動許可される」と書くと、入れていない環境には嘘になる。
        """
        plain = client.get("/admin/claude-config.txt").text
        assert "許可プロンプトは出ない" not in plain

        withhook = client.get("/admin/claude-config.txt?hook=1").text
        assert "許可プロンプトは出ない" in withhook
        assert "`$(...)`" in withhook
        # それ以外は同じブロック
        assert withhook.startswith("<!-- BEGIN chiezo (auto-generated) -->")
        assert "/v1/sources" in withhook

    def test_mcp_json_returns_server_entry(self, client):
        """MCP 登録断片(.mcp.json の中身)。URL はアクセス元から導出した <base>/mcp。"""
        res = client.get(
            "/admin/claude-config.mcp.json", headers={"Host": "192.168.1.10:9000"}
        )
        assert res.status_code == 200
        assert res.headers["content-type"].startswith("application/json")
        assert res.json() == {
            "mcpServers": {
                "chiezo": {"type": "http", "url": "http://192.168.1.10:9000/mcp"}
            }
        }

    def test_config_txt_mentions_mcp_only_with_mcp(self, client):
        """MCP の使い分けの指示は ?mcp=1 のときだけ出す。

        登録はスクリプト側の既定なので通常は付いてくるが、`--no-mcp` の環境に
        「MCP ツールを優先」と書くと嘘になるため、API はパラメータで受け取る。
        """
        plain = client.get("/admin/claude-config.txt").text
        assert "mcp__chiezo__" not in plain
        # 登録は既定なので、再生成の案内に引き継ぐのは opt-out した --no-mcp のほう
        assert "--no-mcp" in plain

        withmcp = client.get("/admin/claude-config.txt?mcp=1").text
        assert "mcp__chiezo__" in withmcp
        assert "単発の参照は MCP ツールを優先" in withmcp
        assert "--no-mcp" not in withmcp
        # それ以外は同じブロック
        assert withmcp.startswith("<!-- BEGIN chiezo (auto-generated) -->")
        assert "/v1/sources" in withmcp

    def test_hook_script_is_served_with_origin_baked_in(self, client):
        """フック本体は、アクセス元から導出したベース URL を埋め込んで配られる。"""
        res = client.get(
            "/admin/claude-config.hook.py", headers={"Host": "192.168.1.10:9000"}
        )
        assert res.status_code == 200
        assert res.headers["content-type"].startswith("text/x-python")
        assert res.text.startswith("#!/usr/bin/env python3")
        assert 'CHIEZO_ORIGIN = "http://192.168.1.10:9000"' in res.text
        # 差し替え漏れ(localhost のまま配る)は起きていない
        assert "http://localhost:7010" not in res.text

    def test_hook_settings_json_keeps_path_placeholder(self, client):
        """設置先はクライアント側で決まるので、パスはプレースホルダのまま返す。"""
        res = client.get("/admin/claude-config.hook.json")
        assert res.status_code == 200
        assert res.headers["content-type"].startswith("application/json")
        entries = res.json()["hooks"]["PreToolUse"]
        assert entries[0]["matcher"] == "Bash"
        assert entries[0]["hooks"][0]["command"] == "{{HOOK_PATH}}"

    def test_config_html_has_all_blocks_and_copy_buttons(self, client):
        res = client.get("/admin/claude-config")
        assert res.status_code == 200
        # CLAUDE.md ブロック・権限ファイル・フック設定・MCP 登録を、それぞれのコピーボタン付きで出す
        assert 'id="config-block"' in res.text
        assert 'id="config-perms"' in res.text
        assert 'id="config-hook"' in res.text
        assert 'id="config-mcp"' in res.text
        assert 'id="copy-block"' in res.text
        assert 'id="copy-perms"' in res.text
        assert 'id="copy-hook"' in res.text
        assert 'id="copy-mcp"' in res.text
        assert "BEGIN chiezo" in res.text
        assert "permissions" in res.text
        assert "/admin/claude-config.hook.py" in res.text
        assert "/admin/claude-config.mcp.json" in res.text

    def test_config_html_puts_defaults_before_optional_sections(self, client):
        """既定で入る設定(CLAUDE.md ブロック → MCP → 権限)を先に、任意のフックを後に置く。

        画面を上から読んだ順が「既定で何が入るか」になるようにするための並び。
        """
        text = client.get("/admin/claude-config").text
        order = [text.index(f'id="config-{n}"') for n in ("block", "mcp", "perms", "hook")]
        assert order == sorted(order), "既定の設定が任意のフックより後に来ている"

    def test_config_html_previews_the_script_defaults(self, client):
        """プレビューはスクリプトの既定と一致させる: MCP 登録は入り、フックは入らない。

        ここがずれると、管理画面で見た内容と実際に書き込まれる内容が食い違う。
        """
        text = client.get("/admin/claude-config").text
        assert "mcp__chiezo__" in text          # MCP は既定で登録するので使い分けが載る
        assert "許可プロンプトは出ない" not in text  # フックは --with-hook のときだけ

    def test_admin_links_to_config_page(self, client):
        res = client.get("/admin/server")
        assert '/admin/claude-config' in res.text


class TestBrowsePages:
    def test_browse_source_top_lists_docs_in_doc_id_order(self, client):
        """未検索のトップは全件一覧(doc_id 昇順)。検索フォームも残っていること。

        以前は「一覧はフルスキャンでタイムアウトする」としてフォームだけ出していたが、
        doc_id は主キーなので昇順の頁送りは索引を歩くだけで済む。notes のような
        小さなソースを頭から確かめる導線として一覧を出す。
        """
        res = client.get("/search/jawiki/")
        assert res.status_code == 200
        assert "<form" in res.text
        pos = [res.text.find(f'"/search/jawiki/doc/{i}"') for i in (1, 2, 3)]
        assert all(p >= 0 for p in pos), "一覧に doc が出ていない"
        assert pos == sorted(pos), "doc_id 昇順で並んでいない"

    def test_browse_listing_has_doc_id_and_tags_columns(self, client):
        """一覧の列は doc_id / title / tags / snippet の順(3 経路とも同じ表)。"""
        for params in ({}, {"q": "東京都"}, {"tag": "関東地方"}):
            res = client.get("/search/jawiki/", params=params)
            assert "<th>doc_id</th><th>title</th><th>tags</th><th>snippet</th>" in res.text, params
        # 東京都(doc_id=1)のタグが一覧のセルに出る
        assert "関東地方" in client.get("/search/jawiki/").text

    def test_browse_top_paging(self, client, monkeypatch):
        """100 件を超えたら頁送り。フィクスチャは小さいので PAGE_SIZE を絞って確かめる。"""
        from app.views import browse

        monkeypatch.setattr(browse, "PAGE_SIZE", 2)
        first = client.get("/search/jawiki/").text
        assert "次の2件" in first and "前の2件" not in first
        assert '"/search/jawiki/doc/1"' in first
        assert '"/search/jawiki/doc/3"' not in first
        second = client.get("/search/jawiki/", params={"page": 2}).text
        assert "前の2件" in second
        assert '"/search/jawiki/doc/3"' in second

    def test_browse_search_paging_keeps_the_query(self, client, monkeypatch):
        """検索結果の頁送りリンクは q を保ったまま次ページを指す。"""
        from app.views import browse

        monkeypatch.setattr(browse, "PAGE_SIZE", 1)
        res = client.get("/search/jawiki/", params={"q": "東京都"}).text
        assert "次の1件" in res
        assert "q=%E6%9D%B1%E4%BA%AC%E9%83%BD" in res and "page=2" in res

    def test_browse_source_search(self, client):
        res = client.get("/search/jawiki/", params={"q": "浅草寺"})
        assert res.status_code == 200
        assert "浅草寺" in res.text

    def test_browse_source_unknown(self, client):
        res = client.get("/nosuch/")
        assert res.status_code == 404

    def test_browse_doc(self, client):
        res = client.get("/search/jawiki/doc/2")
        assert res.status_code == 200
        assert "浅草寺" in res.text

    def test_browse_doc_not_found(self, client):
        res = client.get("/search/jawiki/doc/424242")
        assert res.status_code == 404

    def test_links_out(self, client):
        res = client.get("/v1/jawiki/links", params={"title": "浅草寺"})
        assert res.status_code == 200
        body = res.json()
        assert body["direction"] == "out"
        assert "雷門" in body["links"]

    def test_links_resolves_alias(self, client):
        res = client.get("/v1/jawiki/links", params={"title": "東京"})
        assert res.status_code == 200
        assert res.json()["title"] == "東京都"

    def test_links_direction_in_rejected(self, client):
        res = client.get("/v1/jawiki/links", params={"title": "浅草寺", "direction": "in"})
        assert res.status_code == 400

    def test_random(self, client):
        res = client.get("/v1/jawiki/random", params={"limit": 3})
        assert res.status_code == 200
        results = res.json()["results"]
        assert len(results) == 3
        assert all({"doc_id", "title"} <= set(r) for r in results)


def _corpus_dir(tmp_path, built_data_dir, live_version: int = 4, previous_version: int | None = None):
    """世代ファイルとシンボリックリンクを並べた置き場(取り込みが作るのと同じ形)。

    `previous_version` を渡すと、1 つ前の世代(`jawiki-20260601.db`)も置く。
    """
    import shutil
    import sqlite3

    data_dir = tmp_path / "corpus"
    data_dir.mkdir()
    gens = [("20260701", live_version)]
    if previous_version is not None:
        gens.append(("20260601", previous_version))
    for stamp, version in gens:
        path = data_dir / f"jawiki-{stamp}.db"
        shutil.copy(built_data_dir / "jawiki.db", path)
        conn = sqlite3.connect(path)
        conn.execute("UPDATE meta SET schema_version = ?", (version,))
        conn.commit()
        conn.close()
    (data_dir / "jawiki.db").symlink_to("jawiki-20260701.db")
    return data_dir


@pytest.fixture()
def corpus_client():
    """置き場を差し替えて app を立てる。`open(data_dir)` で開く。"""
    from fastapi.testclient import TestClient

    from app.main import app

    mp = pytest.MonkeyPatch()
    clients = []
    # 立て直した app の状態は、終わったら元へ戻す。app は 1 つを使い回すので、
    # 戻さないと後に続くテストが差し替えた置き場を読む
    saved = dict(app.state._state)

    def open_(data_dir):
        mp.setenv("CHIEZO_DATA_DIR", str(data_dir))
        c = TestClient(app)
        c.__enter__()
        clients.append(c)
        return c

    try:
        yield open_
    finally:
        for c in clients:
            c.__exit__(None, None, None)
        mp.undo()
        app.state._state.clear()
        app.state._state.update(saved)


class TestOldSchemaIsNotRegistered:
    """schema_version 4 より前の DB は登録しない(足りない表を前提にした問い合わせが通らない)。

    黙って消えたように見せない —— ログに「取り込み直す」と出し、管理画面にも並べる。
    """

    def test_it_is_skipped_with_a_hint_to_reingest(
        self, tmp_path, built_data_dir, corpus_client, caplog,
    ):
        data_dir = _corpus_dir(tmp_path, built_data_dir, live_version=3)
        with caplog.at_level("WARNING", logger="chiezo.app"):
            c = corpus_client(data_dir)

        assert c.get("/v1/jawiki/doc", params={"title": "東京都"}).status_code == 404
        assert c.get("/v1/sources").json()["sources"] == []
        assert any(
            "unsupported schema_version=3" in r.message and "re-run ingest" in r.message
            for r in caplog.records
        )

    def test_the_admin_page_says_to_reingest(self, tmp_path, built_data_dir, corpus_client):
        c = corpus_client(_corpus_dir(tmp_path, built_data_dir, live_version=2))

        html = c.get("/admin/memory").text
        assert "登録できなかったソースがあります" in html
        assert "jawiki: schema_version=2 は読めません(対応は 4)。取り込み直してください" in html

    def test_nothing_is_listed_when_all_are_readable(self, client):
        assert "登録できなかったソース" not in client.get("/admin/memory").text


class TestPreviousGeneration:
    """記憶の面に、1 つ前の世代(戻す先)の中身を添える。"""

    def test_it_shows_what_the_previous_generation_holds(
        self, tmp_path, built_data_dir, corpus_client, monkeypatch,
    ):
        from app.views import admin

        monkeypatch.setattr(admin, "TRIGGER_URL", "http://trigger.test")
        c = corpus_client(_corpus_dir(tmp_path, built_data_dir, previous_version=4))

        html = c.get("/admin/memory").text
        assert "1 つ前: 2026-06-01" in html
        assert "DBを1つ前へ戻す" in html
        # 件数・大きさ・版・焼いた時刻(日本時間)
        assert "11 件 / " in html
        assert " KiB / schema_version 4 / " in html
        assert " JST に焼いた" in html

    def test_an_old_schema_generation_cannot_be_rolled_back_to(
        self, tmp_path, built_data_dir, corpus_client, monkeypatch,
    ):
        """戻すとリンクの先が登録されなくなり、ソースごと見えなくなる。"""
        from app.views import admin

        monkeypatch.setattr(admin, "TRIGGER_URL", "http://trigger.test")
        called = []

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def post(self, url):
                called.append(url)

        monkeypatch.setattr(admin.httpx, "Client", FakeClient)
        c = corpus_client(_corpus_dir(tmp_path, built_data_dir, previous_version=3))

        html = c.get("/admin/memory").text
        assert "1 つ前: 2026-06-01(schema_version 3 のため戻せません)" in html
        assert "DBを1つ前へ戻す" not in html
        assert "schema_version 3 / " in html  # 中身は読めるぶんだけ出す

        res = c.post("/admin/source/jawiki/rollback", data={"back": ""}, follow_redirects=False)
        assert res.status_code == 409
        assert "取り込み直してください" in res.json()["reason"]
        assert called == []  # 取り込み側へは頼まない

    def test_no_previous_generation(self, client):
        assert "戻せる世代はありません" in client.get("/admin/memory").text


class TestGenerationInfo:
    def test_reads_meta_and_count(self, built_data_dir):
        from app import registry

        info = registry.generation_info((built_data_dir / "jawiki.db").resolve())
        assert info.schema_version == 4 and info.supported
        assert info.doc_count == 11
        assert info.built_at and info.size

    def test_an_unreadable_file_does_not_raise(self, tmp_path):
        from app import registry

        broken = tmp_path / "jawiki-20260101.db"
        broken.write_bytes(b"not a database")
        info = registry.generation_info(broken)
        assert info.size == len(b"not a database")
        assert info.schema_version is None and info.doc_count is None
        assert not info.supported

        gone = registry.generation_info(tmp_path / "jawiki-20250101.db")
        assert gone.size is None and not gone.supported

    def test_a_slow_count_is_given_up(self, built_data_dir, monkeypatch):
        """持ち時間を超えたら件数は出さない(画面を待たせない)。"""
        from app import registry

        monkeypatch.setattr(registry, "GENERATION_COUNT_TIMEOUT", -1.0)
        monkeypatch.setattr(registry, "GENERATION_PROGRESS_STEP", 1)
        monkeypatch.setattr(registry, "_generation_cache", {})
        info = registry.generation_info((built_data_dir / "jawiki.db").resolve())
        assert info.doc_count is None
        assert info.schema_version == 4  # 版は読めている(締め切りは COUNT にだけ掛かる)


class TestRankIndexPath:
    """大きいタグ向けの INDEXED BY 経路。並びも結果も既定の経路と同じでなければならない。

    経路の選択は本番規模の費用で決まるので、テスト用の小さな DB では選ばれない。
    費用比を振り切って経路だけ通し、両者が一致することを見る。
    """

    def test_matches_the_default_path(self, client, monkeypatch):

        params = {"tag": "日本の都道府県,日本の山", "limit": 3, "fields": "doc_id,title"}
        default = client.get("/v1/jawiki/filter", params=params).json()
        monkeypatch.setattr(main, "DOC_ROW_VS_INDEX_COST", 10**9)
        indexed = client.get("/v1/jawiki/filter", params=params).json()
        assert indexed == default
        assert default["results"], default  # 空同士の一致で通してしまわないため

    def test_switches_on_how_deep_the_page_is(self, built_data_dir):
        """浅い頁では索引を名指しし、末尾に近づいたら素直に docs を読む。

        索引経路の費用は総件数ではなく `doc_count * (offset+limit) / total` 件の走査で、
        頁が末尾に近づくと索引の端まで舐めることになる(336 件のタグの offset=300 が
        150 万件の全走査に落ちて 504 になっていた)。判定に offset が入っていることを
        ここで固定する。
        """
        import dataclasses

        from app.registry import scan_sources

        # app.state は他のテストの TestClient と共有なので、DB から直に読む。
        # 判定は文書数との比で決まるので、件数だけ本番(jawiki 150 万件)に差し替える。
        src = scan_sources(built_data_dir)["jawiki"]
        src = dataclasses.replace(src, doc_count=1_500_000)

        # 25 万件のタグ(「存命人物」)。上位を返す限り索引を数百件走るだけで済む
        assert main.rank_index_hint(src, total=250_000, need=50)
        assert main.rank_index_hint(src, total=250_000, need=200_000)  # 深い頁でもこちらが安い
        # 336 件のタグ(「日本のレストラン」)。索引側は該当が薄すぎて割に合わない
        assert main.rank_index_hint(src, total=336, need=50) == ""
        assert main.rank_index_hint(src, total=336, need=350) == ""  # 末尾 = 索引の全走査
        assert main.rank_index_hint(src, total=0, need=50) == ""

    def test_small_tag_can_be_paged_to_the_end(self, client):
        """末尾の頁でも取りこぼさない(1 リクエストで全件取れる)。"""
        whole = client.get("/v1/jawiki/filter", params={"tag": "日本の都道府県"}).json()
        assert whole["total"] == 2
        tail = client.get(
            "/v1/jawiki/filter", params={"tag": "日本の都道府県", "limit": 1, "offset": 1}
        ).json()
        assert tail["results"] == whole["results"][1:]
        # 総件数ぴったりの limit(索引経路だと端まで走ることになる形)
        exact = client.get(
            "/v1/jawiki/filter", params={"tag": "日本の都道府県", "limit": 2}
        ).json()
        assert exact["results"] == whole["results"]


class TestAutoReload:
    """ブルーグリーン切り替え(シンボリックリンク差し替え)を再起動なしで拾うこと。

    実運用では lifespan の常駐タスクが数秒ごとに refresh_sources を呼ぶ。テストでは
    時間待ちを避けて refresh_sources を直接呼び、検知(登録の差し替え)と
    接続の開き直し(db.get_connection の inode 確認)の両方を見る。
    """

    @staticmethod
    def _swap_symlink(data_dir, target_name):
        """ingest の switch_db と同じ手順(tmp リンク → アトミック rename)。"""
        tmp = data_dir / "jawiki.db.tmp"
        tmp.symlink_to(target_name)
        tmp.replace(data_dir / "jawiki.db")

    def test_get_connection_reopens_when_the_symlink_target_changes(self, tmp_path):
        import sqlite3

        from app import db

        for name, marker in (("a.db", "旧"), ("b.db", "新")):
            conn = sqlite3.connect(tmp_path / name)
            conn.execute("CREATE TABLE t (v TEXT)")
            conn.execute("INSERT INTO t VALUES (?)", (marker,))
            conn.commit()
            conn.close()
        link = tmp_path / "jawiki.db"
        link.symlink_to("a.db")

        try:
            first = db.get_connection(link)
            assert first is db.get_connection(link), "同じ実体の間はキャッシュが効くこと"
            self._swap_symlink(tmp_path, "b.db")
            second = db.get_connection(link)
            assert second is not first
            assert second.execute("SELECT v FROM t").fetchone()[0] == "新"
        finally:
            db.close_thread_connections()

    def test_symlink_swap_is_served_without_restart(self, tmp_path, built_data_dir):
        import shutil
        import sqlite3

        from fastapi.testclient import TestClient

        data_dir = tmp_path / "reload"
        data_dir.mkdir()
        shutil.copy(built_data_dir / "jawiki.db", data_dir / "jawiki-20260701.db")
        data_dir.joinpath("jawiki.db").symlink_to("jawiki-20260701.db")

        mp = pytest.MonkeyPatch()
        mp.setenv("CHIEZO_DATA_DIR", str(data_dir))
        try:
            from app.main import app, refresh_sources

            with TestClient(app) as c:
                assert c.get("/v1/sources").json()["sources"][0]["dump_date"] == "20260701"
                # 接続をキャッシュさせておく(旧世代を掴んだままにならないことを見るため)
                assert c.get("/v1/jawiki/doc", params={"title": "東京都"}).status_code == 200

                # 新世代を用意して切り替え(タイトルを 1 件だけ変えて世代を見分ける)
                new_gen = data_dir / "jawiki-20260801.db"
                shutil.copy(data_dir / "jawiki-20260701.db", new_gen)
                conn = sqlite3.connect(new_gen)
                conn.execute("UPDATE meta SET dump_date = '20260801'")
                conn.execute("UPDATE docs SET title = '新東京都' WHERE title = '東京都'")
                conn.commit()
                conn.close()
                self._swap_symlink(data_dir, new_gen.name)

                assert refresh_sources(app) is True
                assert refresh_sources(app) is False, "変化が無ければ走査しないこと"
                assert c.get("/v1/sources").json()["sources"][0]["dump_date"] == "20260801"
                assert c.get("/v1/jawiki/doc", params={"title": "新東京都"}).status_code == 200
        finally:
            mp.undo()


class TestHasLinks:
    """links を持つソースかの判定(claude_config._has_links)。"""

    @staticmethod
    def _src(path):
        from app.registry import Source

        return Source(
            name="dummy", kind="wikipedia", lang="ja", dump_date="20260701",
            schema_version=4, built_at="", doc_count=0, path=path,
        )

    def _build(self, path, rows, links_at=None):
        import sqlite3

        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE docs (doc_id INTEGER PRIMARY KEY, links TEXT)")
        conn.executemany(
            "INSERT INTO docs (doc_id, links) VALUES (?, ?)",
            [(i, '["x"]' if i == links_at else None) for i in range(rows)],
        )
        conn.commit()
        conn.close()

    def test_detects_links(self, tmp_path):
        from app import claude_config

        path = tmp_path / "with_links.db"
        self._build(path, 10, links_at=3)
        assert claude_config._has_links(self._src(path)) is True

    def test_reports_absence_without_scanning_the_whole_table(self, tmp_path, monkeypatch):
        """判定は先頭 _LINKS_SAMPLE_ROWS 行で打ち切る(全表を舐めない)。

        links は索引が無いので、1 件も無いソースほど全表スキャンが長引く
        (実測: geonames 1300 万件で 3.2 秒)。判定 1 個にその時間は払えないので、
        窓の外にしか links が無い DB では False になるのが仕様どおり。
        """
        from app import claude_config

        monkeypatch.setattr(claude_config, "_LINKS_SAMPLE_ROWS", 5)
        path = tmp_path / "late_links.db"
        self._build(path, 50, links_at=40)
        assert claude_config._has_links(self._src(path)) is False


class TestAttributeGuard:
    """持っていない属性での絞り込みは、0 件ではなく理由を返す。

    条件としては正しいのに必ず 0 件になる組み合わせ(wikipedia に area / feature)は、
    人にも分かりにくく、agent モードでは「絞り込みを付けたまま検索語だけ変えて空振り」を
    延々と繰り返す原因になっていた(実測)。
    """

    def test_area_on_a_wikipedia_source_is_400(self, client):
        res = client.get("/v1/jawiki/search", params={"q": "東京", "area": "東京都"})
        assert res.status_code == 400
        assert "has no feature/area" in res.json()["error"]
        assert "tag" in res.json()["hint"]

    def test_feature_on_a_wikipedia_source_is_400(self, client):
        res = client.get("/v1/jawiki/filter", params={"feature": "tourism=museum"})
        assert res.status_code == 400

    def test_tag_and_bbox_still_work(self, client):
        """wikipedia が持っている属性(タグ・座標)はそのまま引ける。"""
        assert client.get("/v1/jawiki/filter", params={"tag": "日本の都道府県"}).status_code == 200
        assert client.get(
            "/v1/jawiki/filter", params={"bbox": "34.0,134.0,36.0,140.0"}
        ).status_code == 200


class TestUrlLayout:
    """画面の URL は「前置きの下」に置く。

    以前はソース名をそのままルート直下(`/{source}/`)に置いていたため、ルートが
    キャッチオールになり、`ask` や `admin` という名前のソースを足せなかった
    (既存の画面に食われる)。逆に画面を足すときもソース名との衝突を気にする必要があった。
    """

    def test_source_pages_live_under_search(self, client):
        assert client.get("/search/jawiki/").status_code == 200
        assert client.get("/search/jawiki/doc/1").status_code == 200

    def test_root_is_no_longer_a_catch_all(self, client):
        """ソース名と同じ名前の画面を足せる = ルート直下が空いている。"""
        assert client.get("/jawiki/", follow_redirects=False).status_code == 404
        assert client.get("/ask", follow_redirects=False).status_code == 404

    def test_every_link_on_the_admin_page_points_at_the_new_layout(self, client):
        import re

        html = client.get("/admin/memory").text
        stale = [
            href for href in re.findall(r'href="(/[^"]*)"', html)
            # 殻が出す添え物(アイコン・ホーム画面の宣言)は面ではない
            if not href.startswith(
                ("/admin", "/search/", "/ai/", "/v1/",
                 "/healthz", "/apple-touch-icon", "/icon.svg", "/manifest.webmanifest")
            )
        ]
        assert not stale, f"古い URL が残っている: {stale}"

    def test_no_response_builds_a_url_outside_the_new_layout(self, client):
        """応答に載る URL は全部 pages.browse_url / doc_url を通っていること。

        URL の前置きを足したとき、notes の応答だけ手組みのままで `/notes/doc/N` を
        返し続け、たどると 404 になっていた(実際に踏んだ)。組み立てを 1 か所に
        寄せてあっても、そこを通っていない場所が残っていないかは別に確かめる。
        """
        import re

        bodies = [
            client.get("/v1/jawiki/search", params={"q": "浅草寺"}).text,
            client.get("/v1/jawiki/filter", params={"tag": "日本の都道府県"}).text,
        ]
        for body in bodies:
            for url in re.findall(r'"url"\s*:\s*"(/[^"]*)"', body):
                assert url.startswith("/search/"), f"古い形の URL: {url}"

    def test_source_names_never_produce_an_empty_segment(self, client):
        """`/search//doc/4` のような空のソース名を作らない。"""
        from app.pages import browse_url, doc_url

        assert "//" not in doc_url("notes", 4)
        assert browse_url("notes").startswith("/search/notes/")

    def test_user_input_is_escaped_in_the_browse_pages(self, client):
        """URL に紛れ込んだスクリプトが、そのまま HTML に出ないこと。

        CodeQL が反射型 XSS として指摘したのはブラウズ画面で、原因は URL の組み立てに
        `urllib.parse.quote` しか通っていなかったこと。percent-encode は HTML の
        エスケープではないので、HTML に埋めるところでは必ず esc() を通す。
        """
        payload = '<script>alert(1)</script>'
        for params in ({"q": payload}, {"tag": payload}):
            res = client.get("/search/jawiki/", params=params)
            assert res.status_code == 200
            assert payload not in res.text, f"{params} が生のまま出ている"
            assert "&lt;script&gt;" in res.text

    def test_upstream_details_do_not_reach_the_client(self, client):
        """例外の文言・相手の応答本文は返さない(ログにだけ残す)。

        認証の無い画面から内部の構成(接続先ホスト名など)が読めてしまうため。
        """
        res = client.get("/search/nosuch/")
        assert res.status_code == 404
        assert "Traceback" not in res.text

    def test_the_doc_page_does_not_print_the_text_twice(self, client):
        """opening は body の冒頭の写しなので、本文と並べない。

        短いメモ(notes)では opening == body になり、同じ文章が 2 回出ていた。
        """
        res = client.get("/search/jawiki/doc/1")
        assert res.status_code == 200
        body = res.text.split('<pre class="doc-body">')[1].split("</pre>")[0]
        head = body.strip()[:40]
        assert head and body.count(head) == 1, "本文が 2 回出ている"


class TestBuildVersion:
    """動いているイメージがどのコミットかを画面から確かめられるようにする。
    タグは latest で上書きされ、デプロイ先が pull し忘れても外からは見えない。"""

    def test_shows_the_build_time_in_jst_with_the_commit(self, monkeypatch):
        from app import build_info

        monkeypatch.setenv("CHIEZO_BUILD_SHA", "dbdb1fb0123456789")
        monkeypatch.setenv("CHIEZO_BUILD_TIME", "2026-08-14T15:12:00Z")

        # 表示は JST(読む人は日本にいる)。UTC の 15:12 は翌日の 00:12
        assert build_info.describe() == "2026-08-15 00:12 JST (dbdb1fb)"

    def test_says_unknown_when_nothing_was_baked_in(self, monkeypatch):
        """手元ビルドでは渡らない。ビルドを失敗させず、分からないと出す。"""
        from app import build_info

        monkeypatch.delenv("CHIEZO_BUILD_SHA", raising=False)
        monkeypatch.delenv("CHIEZO_BUILD_TIME", raising=False)

        assert build_info.describe() == build_info.UNKNOWN

    def test_a_broken_time_does_not_break_the_page(self, monkeypatch):
        """渡し方を間違えても画面ごと落とさない(出るのは管理画面の 1 行)。"""
        from app import build_info

        monkeypatch.setenv("CHIEZO_BUILD_SHA", "abc1234")
        monkeypatch.setenv("CHIEZO_BUILD_TIME", "きのう")

        assert build_info.describe() == "日時不明 (abc1234)"


class TestHeadingSizes:
    def test_they_shrink_with_depth(self):
        """節が深くなるほど見出しが小さくなること。

        指定を欠いたレベルにはブラウザ既定(h3 なら 1.17em)が効くので、h2 だけ
        小さくしていると h3 のほうが大きくなる。実際に管理画面でそうなっていた。

        **大きさだけで段を表しているわけではない**(h1 は下線、h2 は太い帯、
        h3 は細い帯、h4 は字面だけ)。それでも大きさの逆転は起こしてはいけないので、
        使うレベルが増えたらここも増やす。
        """
        import re

        from app.pages import PAGE_STYLE

        sizes = {
            int(m.group(1)): float(m.group(2))
            for m in re.finditer(r"^  h([1-6]) \{ font-size: ([\d.]+)rem", PAGE_STYLE, re.M)
        }
        assert set(sizes) == {1, 2, 3, 4}, "使っている見出しレベルは全部明示すること"
        assert sizes[1] > sizes[2] > sizes[3] > sizes[4]


class TestAdminHistory:
    """管理画面の「AI への依頼」節。

    **成功と失敗を分けない。** 失敗だけを見ていた頃は「落ちていないのに結果が変」
    「そもそも呼べていたのか」が読めなかった。同じ 1 本の流れなので同じ表に並べ、
    結果の欄で見分ける。**会話と生成も分けない** —— どちらで落ちたか分かって
    いない人が探せなくなるため、種類は列で示す。
    """

    @pytest.fixture()
    def admin(self, tmp_path, built_data_dir, monkeypatch):
        monkeypatch.setenv("CHIEZO_DATA_DIR", str(built_data_dir))
        monkeypatch.setenv("CHIEZO_STATE_DIR", str(tmp_path / "state"))
        from app.main import app

        with TestClient(app) as c:
            yield c

    def test_会話と生成の失敗が同じ表に並ぶ(self, admin):
        from app import ai_log

        ai_log.record(backend="claude", model="opus", effort="high", status=0,
                      reason="claude exited 1", prompt_bytes=307 * 1024)
        ai_log.record(backend="comfyui", model="", effort="", status=502,
                      reason="GPU が落ちています", prompt_bytes=42, kind="image")

        html = admin.get("/admin/status").text
        assert "依頼の履歴" in html
        assert "claude exited 1" in html and "GPU が落ちています" in html
        # 種類の列で見分ける
        assert "会話" in html and "画像" in html
        # 状態 0 は「そもそも繋がらなかった」—— 0 とだけ書くと成功に読める
        assert "届かず" in html

    def test_成功した依頼も同じ表に出る(self, admin):
        """通ったかどうかが読めないと、「呼べていたのか」から調べ直しになる。"""
        from app import usage_store

        usage_store.record("claude", model="opus", input_tokens=120, output_tokens=34)
        html = admin.get("/admin/status").text
        assert "成功" in html
        # トークンは相手が言ったときだけ出す
        assert "入 120" in html and "出 34" in html

    def test_成功した依頼はやり取りの目方が読める(self, admin):
        """**成功の行に「相手が言わなかった」しか出ないと、何をした呼び出しか読めない。**

        中身は残さない約束なので、読めるようにするのは大きさと時間のほう ——
        トークン数を言わない相手(CLI ブリッジ・絵と音)ではこれが唯一の手がかりになる。
        """
        from app import usage_store

        usage_store.record("antigravity", kind="image",
                           prompt_bytes=495, reply_bytes=1_400_000, ms=371_000)
        html = admin.get("/admin/status").text
        assert "依頼 495 B" in html and "応答 1.3 MB" in html
        assert "6 分 11 秒" in html
        # 目方が読めるなら、トークンを言わなかったことをわざわざ書かない
        assert "相手が言わなかった" not in html

    def test_目方を残す前の控えは回数だけと出す(self, admin):
        """古い行は測っていないだけで、相手が黙っていたわけではない。"""
        from app import usage_store

        usage_store.record("claude", model="opus")
        html = admin.get("/admin/status").text
        assert "控えは回数だけ" in html

    def test_失敗だけに絞れる(self, admin):
        from app import ai_log, usage_store

        usage_store.record("claude", model="opus")
        ai_log.record(backend="comfyui", model="", effort="", status=502,
                      reason="GPU が落ちています", prompt_bytes=42, kind="image")
        only = admin.get("/admin/status?ai_failed=1").text
        assert "GPU が落ちています" in only
        # 絞り込み中は成功の行を出さない
        assert "すべて見る" in only

    def test_ページを送れる(self, admin):
        """無人で回る層があるので、依頼は放っておいても増える。"""
        from app import ai_log
        from app.views import ai_history

        for i in range(ai_history.PAGE_SIZE + 3):
            ai_log.record(backend="claude", model="", effort="", status=502,
                          reason=f"失敗 {i}", prompt_bytes=1)
        first = admin.get("/admin/status").text
        # 新しい順なので、いちばん古いものは 1 ページ目に出ない
        assert "失敗 0" not in first
        assert "失敗 12" in first
        second = admin.get("/admin/status?ai_page=2").text
        assert "失敗 0" in second

    def test_おかしなページ番号は範囲に寄せる(self, admin):
        """手で URL をいじられても落とさない。

        **範囲の外は最後のページに寄せる** —— 空の表と「2 / 1 ページ」を見せても
        何が起きたのか読めない(絞り込みを切り替えると件数が減るので普通に起こる)。
        """
        from app import ai_log

        ai_log.record(backend="claude", model="", effort="", status=502,
                      reason="ただ 1 件", prompt_bytes=1)
        for q in ("abc", "-5", "99999"):
            html = admin.get(f"/admin/status?ai_page={q}").text
            assert "1 / 1 ページ" in html
            assert "ただ 1 件" in html

    def test_記録が無ければそう書く(self, admin):
        assert "まだ何も頼んでいません" in admin.get("/admin/status").text

    def test_置き場が無ければ設定を案内する(self, client):
        # module 版の client は CHIEZO_STATE_DIR を持たない
        assert "CHIEZO_STATE_DIR" in client.get("/admin/ai").text

class TestBuildFooter:
    """どの画面にもビルドの印を出す。

    見たいのは「自分がいま見ている画面が新しいのか」で、それは管理画面の中だけの
    関心ではない。会話画面やブラウズ画面で様子がおかしいときも、まずここを見れば
    古いイメージのままかどうかが分かる。
    """

    def test_every_screen_carries_it(self, client):
        for path in ("/admin", "/admin/memory", "/admin/ai", "/admin/server", "/ai/chat"):
            assert '<footer class="page-footer">' in client.get(path).text

    def test_it_says_so_when_the_build_is_unknown(self, client):
        # 空欄にすると「出ていない」のか「情報が無い」のかが読めない
        from app import build_info

        assert build_info.UNKNOWN in client.get("/admin").text


class TestAdminPages:
    """管理画面は 3 つの面に分かれている。

    1 枚に積み上げていた頃は、知識・AI・サーバーが縦に並び、いま見たい節に着くまで
    無関係な表を何度もスクロールすることになっていた。見に来る目的が違う。
    """

    def test_the_entrance_links_to_every_page(self, client):
        html = client.get("/admin").text
        for path in ("/admin/memory", "/admin/ai", "/admin/server"):
            assert f'href="{path}"' in html

    def test_the_entrance_does_not_list_the_sources(self, client):
        """玄関は**いま何が起きているか**だけ。ソースの表を直しに行くのは記憶の面。"""
        # **<style> を除いてから見る** —— 共通の外枠の CSS にコメントで
        # 見出し名が書いてあり、素の本文検索では当たってしまう
        html = re.sub(r"<style>.*?</style>", "", client.get("/admin").text, flags=re.S)
        assert "schema_version" not in html
        # 押すものは置かない（「再構築」の語は、取り込みを起こせないときの案内に出る）
        assert "/admin/rebuild/" not in html

    def test_the_entrance_says_how_much_is_stored(self, client):
        # 数が出ないと、開いた面が空なのか壊れているのかが読めない
        assert "ソース" in client.get("/admin").text

    def test_the_entrance_shows_how_full_the_quotas_are(self, client):
        """**重い仕事を頼む前に、押す画面で枠が見える。**
        使う相手だけを、AI設定の面と同じ表で出す。"""
        from app import usage, usage_store

        if not usage_store.is_enabled():
            return
        text = client.get("/admin/status").text
        # 使う相手がいない素の状態では出さない（列だけの表を置かない）
        has_enabled = any(r["enabled"] for r in usage.rows())
        assert ("AI 使用量</h2>" in text) is bool(has_enabled)

    def test_the_entrance_shows_every_window_not_just_the_tightest(self, client, monkeypatch, tmp_path):
        """**窓は相手が返したぶんを全部出す。**

        いちばん詰まっている 1 つに畳んでいた頃は、5 時間の窓しか見えない相手が
        いた —— 短い窓が詰まっていても週の窓が空いていれば重い仕事は頼めるので、
        片方だけでは頼んでよいかを決められない。
        """
        from app import usage
        from app.views import admin as views_admin

        # 内訳と枠の推移も同じ節に畳んで出るので、控えの置き場ごと用意する
        monkeypatch.setenv("CHIEZO_STATE_DIR", str(tmp_path / "state"))
        monkeypatch.setattr(usage, "rows", lambda: [{
            "id": "codex", "label": "Codex CLI", "enabled": True, "billing": "",
            "quota": usage.Quota(supported=True, windows=[
                usage.Window(id="w1", label="直近 7 日", used_percent=42.0),
                usage.Window(id="w2", label="直近 5 時間", used_percent=91.5),
            ]),
            "spent": {},
        }])
        html = views_admin._usage_html()
        assert "Codex CLI" in html
        assert "92%" in html and "42%" in html
        assert "直近 7 日" in html
        assert client.get("/admin").status_code == 200

    def test_the_entrance_only_shows_the_backends_in_use(self, monkeypatch, tmp_path):
        """使わない相手は出さない（玄関は概況で、設定を見に来る場所ではない）。"""
        from app import usage
        from app.views import admin as views_admin

        # 内訳と枠の推移も同じ節に畳んで出るので、控えの置き場ごと用意する
        monkeypatch.setenv("CHIEZO_STATE_DIR", str(tmp_path / "state"))
        monkeypatch.setattr(usage, "rows", lambda: [
            {"id": "gemini", "label": "Gemini", "enabled": False, "billing": "",
             "quota": usage.Quota(supported=True, windows=[
                 usage.Window(id="w", label="直近 7 日", used_percent=3.0)]),
             "spent": {}},
            {"id": "codex", "label": "Codex CLI", "enabled": True, "billing": "",
             "quota": usage.Quota(supported=True, windows=[
                 usage.Window(id="w", label="直近 7 日", used_percent=18.0)]),
             "spent": {}},
        ])
        html = views_admin._usage_html()
        assert "Codex CLI" in html
        # 表の行に出ないこと(畳んだ読み方の説明には相手の名前として出てくる)
        assert "Gemini" not in html.split('<details id="usage-detail"')[0]

    def test_the_entrance_says_nothing_when_nothing_is_in_use(self, monkeypatch, tmp_path):
        """使う相手が 1 つも無ければ何も出さない（列だけの表を置かない）。"""
        from app import usage
        from app.views import admin as views_admin

        # 内訳と枠の推移も同じ節に畳んで出るので、控えの置き場ごと用意する
        monkeypatch.setenv("CHIEZO_STATE_DIR", str(tmp_path / "state"))
        monkeypatch.setattr(usage, "rows", lambda: [
            {"id": "gemini", "label": "Gemini", "enabled": False, "billing": "",
             "quota": usage.Quota(), "spent": {}},
        ])
        assert views_admin._usage_html() == ""

    def test_the_entrance_says_when_a_quota_was_never_fetched(self, monkeypatch, tmp_path):
        """枠がまだ無い相手も行は出す（最初の 1 回を玄関から始められる）。"""
        from app import usage
        from app.views import admin as views_admin

        # 内訳と枠の推移も同じ節に畳んで出るので、控えの置き場ごと用意する
        monkeypatch.setenv("CHIEZO_STATE_DIR", str(tmp_path / "state"))
        monkeypatch.setattr(usage, "refreshable", lambda: ["codex"])
        monkeypatch.setattr(usage, "rows", lambda: [
            {"id": "codex", "label": "Codex CLI", "enabled": True, "billing": "",
             "quota": usage.Quota(supported=True), "spent": {}},
        ])
        html = views_admin._usage_html()
        assert "まだ取っていない" in html
        assert 'action="/admin/ai/usage/all"' in html

    def test_the_entrance_can_refresh_the_quota(self, monkeypatch, tmp_path):
        """**取り直す口を玄関にも置く。**

        ここは「重い仕事を頼んでよいか」を見に来る画面なので、数字が古いと
        判断できない —— そのために AI設定の面まで開くのは、見に来た目的から遠い。
        """
        from app import usage
        from app.views import admin as views_admin

        # 内訳と枠の推移も同じ節に畳んで出るので、控えの置き場ごと用意する
        monkeypatch.setenv("CHIEZO_STATE_DIR", str(tmp_path / "state"))
        monkeypatch.setattr(usage, "refreshable", lambda: ["claude"])
        monkeypatch.setattr(usage, "rows", lambda: [
            {"id": "claude", "label": "Claude Code CLI", "enabled": True, "billing": "",
             "quota": usage.Quota(supported=True, windows=[
                 usage.Window(id="w", label="直近 7 日", used_percent=10.0)]),
             "spent": {}},
        ])

        html = views_admin._usage_html()

        assert 'action="/admin/ai/usage/all"' in html
        # **押した画面へ戻す** —— 行き先を書き切ると、状況の面から押した人が
        # AI設定の面へ連れて行かれる(行ごとのボタンも同じ)
        assert html.count('name="back" value="/admin/status"') == 2

    def test_the_entrance_does_not_link_to_the_ai_page(self, monkeypatch, tmp_path):
        """玄関から辿れる面はメニューに並んでいる。

        節ごとに「詳しくはあちら」を足すと、同じ行き先が画面の中に何本も増える。
        """
        from app import usage
        from app.views import admin as views_admin

        # 内訳と枠の推移も同じ節に畳んで出るので、控えの置き場ごと用意する
        monkeypatch.setenv("CHIEZO_STATE_DIR", str(tmp_path / "state"))
        monkeypatch.setattr(usage, "refreshable", lambda: ["codex"])
        monkeypatch.setattr(usage, "rows", lambda: [
            {"id": "codex", "label": "Codex CLI", "enabled": True, "billing": "",
             "quota": usage.Quota(supported=True), "spent": {}},
        ])

        html = views_admin._usage_html()

        assert "使わない相手も含めて見る" not in html
        assert '<a href="/admin/ai#ai-usage">' not in html

    def test_the_entrance_does_not_offer_what_cannot_be_asked(self, monkeypatch, tmp_path):
        """聞ける相手がいなければボタンも出さない(押しても何も起きない口を置かない)。"""
        from app import usage
        from app.views import admin as views_admin

        # 内訳と枠の推移も同じ節に畳んで出るので、控えの置き場ごと用意する
        monkeypatch.setenv("CHIEZO_STATE_DIR", str(tmp_path / "state"))
        monkeypatch.setattr(usage, "refreshable", lambda: [])
        monkeypatch.setattr(usage, "rows", lambda: [
            {"id": "claude", "label": "Claude Code CLI", "enabled": True, "billing": "",
             "quota": usage.Quota(supported=False), "spent": {}},
        ])

        assert 'action="/admin/ai/usage/all"' not in views_admin._usage_html()

    def test_refreshing_comes_back_to_where_it_was_pressed(self):
        """外の URL へは戻さない(押した先が別のサイトになる)。"""
        from app.views import ai_usage

        assert ai_usage._back_to("/admin/status") == "/admin/status"
        # トップはもう使用量を出さないので、戻り先にもならない
        assert ai_usage._back_to("/admin") == ai_usage.DEFAULT_BACK
        assert ai_usage._back_to("https://example.com") == ai_usage.DEFAULT_BACK
        assert ai_usage._back_to("//example.com") == ai_usage.DEFAULT_BACK
        assert ai_usage._back_to(None) == ai_usage.DEFAULT_BACK

    def test_the_entrance_shows_the_disk(self, client):
        """**この画面から始まる操作がディスクを一番食う**（取り込み 1 回で数十 GB）。
        押す前に見えるところに置く。"""
        assert "ディスクの空き" in client.get("/admin/status").text

    def test_nothing_running_shows_no_table(self, client):
        """空の表を置くと、いつも何かが動いていないことのほうが目立つ。"""
        assert "いま走っている AI への依頼" not in client.get("/admin/status").text

    def test_every_page_can_reach_the_others(self, client):
        """**どの面にも同じ帯を出す** —— 玄関へ戻ってから選び直す、を毎回させない。"""
        for path in ("/admin/memory", "/admin/ai", "/admin/server"):
            html = client.get(path).text
            assert 'class="admin-nav"' in html
            for other in ("/admin/memory", "/admin/ai", "/admin/server"):
                if other != path:
                    assert f'href="{other}"' in html

    def test_a_running_request_shows_up_at_the_entrance(self, tmp_path, built_data_dir, monkeypatch):
        """**待たされているときに見に来る画面がここ**なので、数だけでは足りない
        —— 何が遅いのかが分からず、結局 AI設定の面まで開くことになる。"""
        monkeypatch.setenv("CHIEZO_DATA_DIR", str(built_data_dir))
        monkeypatch.setenv("CHIEZO_STATE_DIR", str(tmp_path / "state"))
        from app import ai_inflight
        from app.main import app

        with TestClient(app) as c:
            ai_inflight.begin(
                backend="claude", model="fable", effort="", prompt_bytes=42, timeout=900.0
            )
            html = c.get("/admin/status").text

        assert "いま走っている依頼" in html
        assert "claude" in html
        # **「詳しくは」の入口は置かない** —— AI設定の面はメニューから辿れる
        assert 'href="/admin/ai#ai-history"' not in html

    def test_the_top_is_only_the_way_in(self, client):
        """トップは各面への入口だけ。いま動いているものは状況の面に出す。"""
        top = client.get("/admin").text

        assert 'href="/admin/status"' in top
        # 札の説明には名前が出るので、**中身の塊**が無いことを見る
        assert 'id="job-head"' not in top
        assert 'class="job-status' not in top
        assert 'id="ai-usage"' not in top

    def test_the_name_in_the_head_leads_to_the_top(self, client):
        """見出しの名前がトップへのリンクを兼ねる(並びに「トップ」は置かない)。"""
        html = client.get("/admin/memory").text

        assert '<a class="admin-brand" href="/admin">Chiezo 管理画面</a>' in html
        assert ">トップ<" not in html

    def test_the_memory_page_does_not_show_the_ingest(self, client, monkeypatch):
        """取り込みの進み具合は状況の面で見る(同じ塊をいくつもの面に散らさない)。"""
        from app.views import admin

        monkeypatch.setattr(admin, "_fetch_trigger_status",
                            lambda: {"state": "running", "source": "jawiki"})
        html = client.get("/admin/memory").text

        assert 'id="job"' not in html
        assert 'id="job"' in client.get("/admin/status").text

    def test_the_long_term_table_shows_the_db_size(self, client):
        """どのソースがディスクを食っているかは、文書数からは読めない。"""
        html = client.get("/admin/memory").text

        assert "<th>size</th>" in html
        # 大きさは世代のファイルを測る(リンクそのものは数十バイトしかない)
        assert "B</td>" in html

    def test_a_source_a_collection_uses_links_to_it_by_name(self):
        """消せない理由の中の収集の名前をリンクにする(「収集の面へ」を別に添えない)。"""
        from types import SimpleNamespace

        from app.views import admin

        html = admin._delete_source_cell(SimpleNamespace(name="tech & more"), "tech & more", "")

        assert '収集「<a href="/admin/collect/tech%20%26%20more">tech &amp; more</a>」' in html
        assert "収集の面へ" not in html

    def test_the_db_size_follows_the_link(self, tmp_path):
        from app.views import admin

        real = tmp_path / "src-20260101.db"
        real.write_bytes(b"x" * (3 * 1024 * 1024))
        link = tmp_path / "src.db"
        link.symlink_to(real.name)

        assert admin.db_size_text(link) == "3.0 MiB"
        # 読めなくても表は落とさない
        assert admin.db_size_text(tmp_path / "missing.db") == ""

    def test_the_ai_section_reads_like_the_collect_section(self, client, monkeypatch):
        """走っているもの → 履歴(収集の節と同じ並び)。履歴は使用量の表より上。"""
        from app.views import admin

        monkeypatch.setattr(admin, "_running_html", lambda *a, **k: "<h3>いま走っている依頼</h3>")
        monkeypatch.setattr(admin, "_usage_html", lambda *a, **k: '<h3 id="ai-usage">使用量</h3>')
        html = client.get("/admin/status").text
        after = html.split(admin.AI_HEADING, 1)[1]
        assert after.lstrip().startswith("<h3>いま走っている依頼</h3>")
        assert after.index('<details id="ai-history"') < after.index('id="ai-usage"')

    def test_the_ai_page_holds_the_keys_and_the_request_page_holds_the_talking(
        self, client, monkeypatch, tmp_path,
    ):
        """鍵を預ける面(AI)と、頼む面(AIへの依頼)を分ける。

        会話の入口が鍵の面にあると、毎日来る人が一度入れたら開かない表をまたぐ。
        依頼文の言語は生成される設定に載る 1 行なので、その設定の下に置く。
        """
        from app.views.admin import PAGES

        monkeypatch.setenv("CHIEZO_STATE_DIR", str(tmp_path / "state"))
        labels = {path: label for path, label, _note in PAGES}
        assert labels["/admin/ai"] == "AI設定"
        assert labels["/admin/media"] == "AIへの依頼"
        # よく使う依頼の面は、一度済ませたらめったに開かない設定の面より前
        order = [path for path, _label, _note in PAGES]
        assert order.index("/admin/media") < order.index("/admin/ai")

        ai = client.get("/admin/ai").text
        for gone in ("ためた知識を使う AI", ">AI の相手<", "依頼文の言語", "AI と話す(Chiezo"):
            assert gone not in ai, gone
        assert "AI依頼: " in ai and "「答える」層" not in ai

        asking = client.get("/admin/media").text
        # 会話の入口は、作ってもらう口の 1 つ前
        talk = asking.index("<h2>AIと会話する</h2>")
        assert asking.index("<h2>見比べ</h2>") < talk
        if "<h2>作ってもらう</h2>" in asking:
            assert talk < asking.index("<h2>作ってもらう</h2>")

        server = client.get("/admin/server").text
        assert server.index('id="claude-config"') < server.index("依頼文の言語")
        res = client.post("/admin/ai/prompt-language", data={"language": "ja"},
                          follow_redirects=False)
        assert res.headers["location"] == "/admin/server#claude-config"

    def test_each_page_holds_only_its_own_section(self, client):
        memory = client.get("/admin/memory").text
        ai = client.get("/admin/ai").text
        server = client.get("/admin/server").text

        status = client.get("/admin/status").text
        assert "長期記憶" in memory and "長期記憶" not in ai
        # 依頼の履歴と使用量は状況の面だけ(同じ表を 2 つの面に並べない)
        assert "依頼の履歴" in status and "依頼の履歴" not in ai
        assert 'id="ai-usage"' not in ai
        assert "いま動いているビルド" in server and "いま動いているビルド" not in memory


class TestTheFrontDoorReadsTopToBottom:
    """玄関は塊が縦に並ぶだけなので、**何の表示なのかを見出しで言う**。

    並びは「取り込み → いま走っている AI → 使用量」。動いているものが先で、
    溜まった数は後 —— 見に来るのはたいてい「いま何が動いているか」のほう。
    """

    def test_the_ingest_block_says_what_it_is(self, client):
        html = client.get("/admin/status").text

        assert "取り込み(素材を長期記憶へ焼く)" in html
        # **コードの中の言葉は画面に出さない**
        assert "ingest" not in html

    def test_a_collect_run_says_which_sweep_it_is(self, client, monkeypatch, tmp_path):
        """取り込みは収集の名前しか運べないので、**どの巡回のぶんかは控えから引く**。

        相手も 1 回に見る量も巡回ごとに違うので、待たされているときに知りたいのは
        たいてい「ざっと見るなのか整理なのか」のほう。
        """
        monkeypatch.setenv("CHIEZO_STATE_DIR", str(tmp_path / "state"))
        monkeypatch.setenv("CHIEZO_NOTES_DIR", str(tmp_path / "corpus"))
        from app import collect
        from app.views import admin

        collect.create("news", prompt="p", interval_minutes=60,
                       sweeps=[{"name": "ざっと見る"}, {"name": "整理"}])
        collect.mark_pending("news", "整理")

        html = admin._job_status_html(
            {"state": "running", "source": "news", "started_at": "2026-09-19T01:00:00+00:00"}
        )

        assert "巡回: 整理" in html
        # **日時は日本時間**（実行ログと揃わないと 9 時間ずれたまま突き合わせる）
        assert "2026-09-19 10:00 JST" in html

    def test_a_finished_run_does_not_claim_a_sweep(self, client, monkeypatch, tmp_path):
        """終わったあとの控えは前の回のもの。走っていないときに出すと、
        いつのものか読めない札になる。
        """
        monkeypatch.setenv("CHIEZO_STATE_DIR", str(tmp_path / "state"))
        monkeypatch.setenv("CHIEZO_NOTES_DIR", str(tmp_path / "corpus"))
        from app import collect
        from app.views import admin

        collect.create("news", prompt="p", interval_minutes=60, sweeps=[{"name": "整理"}])
        collect.mark_pending("news", "整理")

        html = admin._job_status_html({"state": "done", "source": "news"})

        assert "巡回:" not in html

    def test_a_source_that_is_not_a_collection_breaks_nothing(self, client):
        from app.views import admin

        html = admin._job_status_html({"state": "running", "source": "jawiki"})

        assert "ソース: jawiki" in html
        assert "巡回:" not in html

    def test_what_is_running_comes_before_how_much_was_used(self, client, monkeypatch):
        """動いているものが先で、溜まった数は後 —— 見に来るのはたいてい前者。

        **使用量の表が出る形にしてから見る** —— 相手が 1 つも有効でないと
        あの節ごと出ないので、並びを確かめようがない。
        """
        from app.views import admin, ai_usage

        monkeypatch.setattr(admin, "_usage_html", lambda request=None: "<h2 id='ai-usage'>使用量</h2>")
        monkeypatch.setattr(
            admin, "_running_html",
            lambda running, done=None: "<h2 id='running-now'>いま走っている</h2>",
        )
        html = client.get("/admin/status").text

        usage = html.index("id='ai-usage'")
        assert html.index('id="job-head"') < usage
        assert html.index("id='running-now'") < usage
        assert ai_usage.SECTION_ANCHOR == "ai-usage"


class TestTheRoundShowsWhatAlreadyFinished:
    """**1 回の取り込みで何本も走る。** 巡回は区画ごとに AI を呼ぶので、玄関に
    出るのは**いま飛んでいる 1 本だけ**だった —— 終わったぶんは控えへ移るので、
    「この回で何本目か」「さっきのは通ったのか」が玄関からは読めない。
    """

    @staticmethod
    def _job(source: str, at: str = "2026-09-23T00:00:00+00:00") -> dict:
        return {"state": "running", "source": source, "started_at": at}

    def test_a_collection_round_shows_what_it_already_did(self, monkeypatch):
        from app.views import admin

        monkeypatch.setattr(admin, "_is_collection", lambda name: True)
        monkeypatch.setattr(
            admin.usage_store, "calls_by",
            lambda caller, since, limit=100: [
                {"at": "2026-09-23T00:05:00+00:00", "backend": "codex", "model": "gpt",
                 "effort": "", "kind": "chat", "prompt_bytes": 100, "ms": 9000,
                 "caller": caller},
            ],
        )

        [row] = admin._round_done(self._job("myapp_meals"))

        assert row["state"] == "終わった"
        assert row["caller"] == "collect:myapp_meals"

    def test_it_asks_from_when_the_round_started(self, monkeypatch):
        """**前の回のぶんまで引っ張ってきては意味が変わる。**"""
        from app.views import admin

        asked = {}
        monkeypatch.setattr(admin, "_is_collection", lambda name: True)
        monkeypatch.setattr(
            admin.usage_store, "calls_by",
            lambda caller, since, limit=100: asked.update(since=since) or [],
        )

        admin._round_done(self._job("myapp_meals", "2026-09-23T01:23:00+00:00"))

        assert asked["since"] == "2026-09-23T01:23:00+00:00"

    def test_a_dump_source_has_no_round(self, monkeypatch):
        """ダンプのソースを焼いている回には、回という括りが無い。"""
        from app.views import admin

        monkeypatch.setattr(admin, "_is_collection", lambda name: False)

        assert admin._round_done(self._job("jawiki")) == []

    def test_nothing_running_means_nothing_to_gather(self):
        from app.views import admin

        assert admin._round_done(None) == []
        assert admin._round_done({"state": "done", "source": "myapp_meals"}) == []

    def test_the_running_one_comes_first(self):
        """走っているものが先頭に来ていないと、いちばん知りたい
        「いま何が詰まっているか」が下へ流れる。"""
        from app.views import admin

        now = {"at": "2026-09-23T00:10:00+00:00", "kind": "chat", "backend": "codex",
               "model": "", "effort": "", "state": "走っている", "prompt_bytes": 1,
               "prompt": "", "caller": "collect:x"}
        done = {**now, "state": "終わった", "ms": 9000}

        html = admin._running_html([now], [done])

        assert html.index("走っている") < html.index("終わった")

    def test_a_finished_row_shows_how_long_it_took(self):
        """**経過(いまとの差)だと、終わっているのに時計が進み続けて見える。**"""
        from app.views import admin

        done = {"at": "2026-09-23T00:10:00+00:00", "kind": "chat", "backend": "codex",
                "model": "", "effort": "", "state": "終わった", "prompt_bytes": 1,
                "prompt": "", "caller": "collect:x", "ms": 9000}

        html = admin._running_html([], [done])

        assert "9.0 秒" in html

    def test_a_bridge_says_what_the_running_one_is_doing_and_how_many_wait(self, monkeypatch):
        """agy は 1 本ずつしか通さない。長い 1 本の後ろで待っている頼みが「終わらない」に
        見えていたので、いちばん古い 1 本に手順と道具と最後の動きを、後ろの待ちの数を添え、
        後から来たほうには「枠を待っている」と出す。"""
        from app import answer
        from app.views import admin

        monkeypatch.setattr(answer, "bridge_progress", lambda ids: {"antigravity": {
            "running": {"summary": "手順 34・道具 search_web×12", "quiet_seconds": 420},
            "waiting": 1,
        }})
        first = {"at": "2026-09-23T00:10:00+00:00", "kind": "chat", "backend": "antigravity",
                 "model": "", "effort": "", "state": "走っている", "prompt_bytes": 1,
                 "prompt": "", "caller": "collect:x"}
        second = {**first, "at": "2026-09-23T00:20:00+00:00", "caller": "collect:y"}

        html = admin._running_html([second, first])

        assert "手順 34・道具 search_web×12・最後の動きから ⚠️ 420 秒・後ろに 1 本待ち" in html
        assert "枠を待っている" in html

    def test_an_empty_round_still_shows_nothing(self):
        from app.views import admin

        assert admin._running_html([], []) == ""


class TestNotTakingOrdersFromTheCliItDrives:
    """**Chiezo が動かしている CLI から、AI を使う口への依頼を断る。**

    相手を指名して頼んでいるのに、指名された側が別の相手へ聞きに行く ——
    依頼として成立していないし、誰が答えたのかも誰の枠を使ったのかも読めなくなる。

    **道具を取り上げるだけでは止まらない。** MCP から生成の道具を外した口を
    用意しても、ブリッジ越しの相手はシェルを持っているので REST の口を直接叩ける
    (実際に `Python-urllib/3.11` から、こちらの依頼文を英訳した生成が立った)。

    **生成の口はここに無い。** あちらは「会話している相手に、その相手自身を頼む」のは
    通すので、相手まで見る検査が本体側にある(`tests/test_media.py`)。

    **この一覧は取りこぼしうる。** AI を使う口が増えたらここにも足すこと ——
    足し忘れは、枠が二重に減って初めて気づく類の漏れになる。
    """

    ASKING = (
        ("GET", "/v1/ask?q=test"),
        ("POST", "/v1/chat"),
        ("POST", "/v1/ai/complete"),
        ("POST", "/v1/media/transcribe"),
        ("POST", "/v1/collect/draft"),
        ("POST", "/v1/collect/draft-extract"),
        ("POST", "/v1/collect/whatever/run"),
    )

    @pytest.fixture()
    def as_bridge(self, monkeypatch):
        from app import media

        monkeypatch.setattr(
            media, "bridge_addresses", lambda: {"testclient": "antigravity"})

    def test_every_way_of_asking_an_ai_is_refused(self, client, as_bridge):
        for method, path in self.ASKING:
            res = client.request(method, path, json={})
            assert res.status_code == 403, f"{method} {path} が通ってしまった"
            assert "AI への依頼" in res.text

    def test_reading_is_still_allowed(self, client, as_bridge):
        """ブリッジの値打ちは「Chiezo の知識を引かせる」ことなので、読む口は通す。"""
        for path in ("/v1/sources", "/v1/jawiki/search?q=東京"):
            assert client.get(path).status_code != 403

    def test_everyone_else_is_let_through(self, client, monkeypatch):
        from app import media

        monkeypatch.setattr(media, "bridge_addresses", dict)
        assert client.post("/v1/media/image", json={}).status_code != 403


class TestRefusingWritesFromTheCli:
    """**Chiezo が動かしている CLI からは、書き込み・設定・画面を断る**
    (`refuse_writes_from_the_cli`)。CLI に開けるのは知識を引く口だけ。
    """

    WRITES = (
        ("POST", "/admin/keys"),
        ("POST", "/admin/source/jawiki/delete"),
        ("POST", "/admin/ai/enabled"),
        ("POST", "/v1/chiezo_memory"),
        ("PATCH", "/v1/chiezo_memory/1"),
        ("DELETE", "/v1/chiezo_memory/1"),
        ("POST", "/v1/stores"),
        ("DELETE", "/v1/collect/news"),
        ("POST", "/v1/collect/news/enabled"),
        ("POST", "/v1/thumbs"),
        ("POST", "/tasks"),
    )
    # GET でも断る。画面(鍵の設定・AI の控え)と、GET のまま収集を走らせる口
    UNREADABLE = ("/admin", "/admin/", "/admin/ai/transcripts/x", "/v1/collect/fetch?source=news")

    @pytest.fixture()
    def as_bridge(self, monkeypatch):
        from app import media

        monkeypatch.setattr(
            media, "bridge_addresses", lambda: {"testclient": "antigravity"})

    def test_writes_are_refused(self, client, as_bridge):
        for method, path in self.WRITES:
            res = client.request(method, path, json={})
            assert res.status_code == 403, f"{method} {path} が通ってしまった"
            assert "CLI からは使えません" in res.text

    def test_screens_and_side_effecting_gets_are_refused(self, client, as_bridge):
        for path in self.UNREADABLE:
            assert client.get(path).status_code == 403, f"GET {path} が通ってしまった"

    def test_reading_and_the_allowed_writes_still_pass(self, client, as_bridge):
        """知識を引く口(GET・読むだけの SQL・MCP の知識の口)は通す。"""
        for path in ("/v1/sources", "/v1/jawiki/search?q=東京", "/v1/chiezo_memory/recent"):
            assert client.get(path).status_code != 403, f"GET {path}"
        assert client.post("/v1/jawiki/query", json={"sql": "SELECT 1"}).status_code != 403
        # /mcp/knowledge は MCP の実体が lifespan で立つのでここでは叩かない(下の表で見る)

    def test_asking_an_ai_keeps_its_own_reason(self, client, as_bridge):
        """AI を使う口は、手前の中間層が理由を添えて断る(ここで別の文言に変えない)。"""
        res = client.post("/v1/ai/complete", json={})
        assert res.status_code == 403
        assert "AI への依頼" in res.text

    def test_everyone_else_can_still_write(self, client, monkeypatch):
        from app import media

        monkeypatch.setattr(media, "bridge_addresses", dict)
        res = client.post("/v1/chiezo_memory", json={})
        assert "CLI からは使えません" not in res.text

    @pytest.mark.parametrize("method,path,allowed", [
        ("POST", "/mcp/knowledge", True),
        ("DELETE", "/mcp/knowledge/", True),
        ("POST", "/v1/osm_japan/query", True),
        ("POST", "/v1/media/image", True),
        ("POST", "/v1/media/video/", True),
        ("POST", "/v1/media/upload", False),
        ("POST", "/v1/media/jobs/x/cancel", False),
        ("POST", "/v1/a/b/query", False),
        ("POST", "/mcp/", True),
        ("POST", "/mcpX", False),
        ("GET", "/adminx", True),
        ("HEAD", "/admin/keys", False),
    ])
    def test_the_rule_itself(self, method, path, allowed):
        from app.main import bridge_may_call

        assert bridge_may_call(method, path) is allowed


class TestLettingTheBrowserRead:
    """**許可したオリジンにだけ、応答の中身を読ませる**(`CHIEZO_CORS_ORIGINS`)。

    印が無いと、ブラウザは届いた応答を JS へ渡さない —— サーバー側には 200 が
    並ぶので、開けたつもりで読めていないことに気づきにくい。
    """

    ALLOWED = "https://travel.example.test"

    @pytest.fixture()
    def allowing(self, client, monkeypatch):
        monkeypatch.setenv("CHIEZO_CORS_ORIGINS", f"{self.ALLOWED}, http://localhost:7040")
        return client

    def test_nobody_by_default(self, client, monkeypatch):
        """既定は誰にも開けない(認証の無い読み取り口なので)。"""
        monkeypatch.delenv("CHIEZO_CORS_ORIGINS", raising=False)
        res = client.get("/v1/sources", headers={"Origin": self.ALLOWED})

        assert "access-control-allow-origin" not in res.headers

    def test_the_allowed_one_can_read(self, allowing):
        res = allowing.get("/v1/sources", headers={"Origin": self.ALLOWED})

        assert res.headers["access-control-allow-origin"] == self.ALLOWED
        assert "Origin" in res.headers["vary"]

    def test_another_origin_cannot(self, allowing):
        res = allowing.get("/v1/sources", headers={"Origin": "https://other.example.test"})

        assert "access-control-allow-origin" not in res.headers

    def test_a_longer_name_is_not_a_match(self, allowing):
        """前方一致にすると `https://travel.example.test.attacker.example` まで通る。"""
        res = allowing.get("/v1/sources", headers={"Origin": f"{self.ALLOWED}.attacker.example"})

        assert "access-control-allow-origin" not in res.headers

    def test_credentials_are_never_allowed(self, allowing):
        res = allowing.get("/v1/sources", headers={"Origin": self.ALLOWED})

        assert "access-control-allow-credentials" not in res.headers

    def test_the_preflight_is_answered_without_reaching_the_route(self, allowing):
        """GET しか持たない口は OPTIONS に 405 を返すので、手前で答える。"""
        res = allowing.request(
            "OPTIONS", "/v1/sources",
            headers={"Origin": self.ALLOWED, "Access-Control-Request-Method": "GET"},
        )

        assert res.status_code == 204
        assert res.headers["access-control-allow-methods"] == "GET, OPTIONS"

    def test_the_preflight_of_an_unknown_origin_is_refused(self, allowing):
        res = allowing.request(
            "OPTIONS", "/v1/sources",
            headers={"Origin": "https://other.example.test", "Access-Control-Request-Method": "GET"},
        )

        assert res.status_code == 403
        assert "access-control-allow-origin" not in res.headers


class TestNotBakingOverWhatCannotBeRead:
    """**溜めたものが読めないまま焼かない。**

    `stream_previous` はソース表に名前が無ければ黙って 0 行を返す —— 読めないことと
    空であることが区別できない。そのまま焼くと、その回の成果だけの世代ができて
    溜めたものが丸ごと入れ替わる（本番で 597,068 件の収集が 3 件になった）。
    """

    class _Src:
        def __init__(self, doc_count: int):
            self.doc_count = doc_count

    class _Item:
        name = "meals"

        def __init__(self, partitions):
            self.partitions = partitions

    def test_a_collection_never_baked_is_let_through(self):
        """消して作り直す道は塞がない（台帳が空なら比べる相手も無い）。"""
        from app.main import _previous_unreadable

        assert _previous_unreadable(self._Item([]), {}) == ""

    def test_a_generation_on_disk_that_is_not_in_the_table_is_refused(self, tmp_path):
        """**焼いた世代はあるのに、表に載っていない** —— 差し替えの最中を掴んだ形。"""
        from app.main import _previous_unreadable

        item = self._Item([{"key": "a", "count": 300}, {"key": "b", "count": 297}])
        (tmp_path / "meals.db").write_bytes(b"")

        assert "読めていません" in _previous_unreadable(item, {}, tmp_path)

    def test_a_ledger_without_a_generation_is_let_through(self, tmp_path):
        """**1 回目の焼きが落ちた収集を、二度と走れなくしない。**

        台帳は焼く前に作られる（`plan_partitions`）ので、台帳だけ持った収集は
        ありうる。そこで断ると、その収集は永遠に止まる。
        """
        from app.main import _previous_unreadable

        item = self._Item([{"key": "a", "count": 300}])

        assert _previous_unreadable(item, {}, tmp_path) == ""

    def test_an_empty_generation_is_refused(self):
        """差し替えの途中で 0 件の世代を掴むことがある。"""
        from app.main import _previous_unreadable

        item = self._Item([{"key": "a", "count": 300}])

        assert "0 件です" in _previous_unreadable(item, {"meals": self._Src(0)})

    def test_a_readable_generation_is_let_through(self):
        from app.main import _previous_unreadable

        item = self._Item([{"key": "a", "count": 300}])

        assert _previous_unreadable(item, {"meals": self._Src(597_068)}) == ""


class TestRunningOnePartitionFromOutside:
    """**区画を名指しして 1 回走らせる。**

    外のアプリの区画の地図から「ここを 1 回見て」と頼む道。
    割り込みとは別物で、**ふつうの回として走る** —— 印が付き、進み具合も進む。
    あちらは進み具合を動かさないので、押しても画面が変わらず「何も起きない」と見えた。
    """

    def test_the_named_partition_is_carried_into_the_run(self, monkeypatch):
        from app import collect

        once = collect.normalize_run_once(
            {"partitions": ["35.6,139.7/35.7,139.8"], "backend": "codex", "model": "gpt-6-sol"}
        )

        assert once["partitions"] == ["35.6,139.7/35.7,139.8"]
        assert once["backend"] == "codex"

    def test_a_worker_beats_a_named_backend(self):
        """空いている相手に選ばせる道も渡せる（枠を見て選ぶのはワーカーの仕事）。"""
        from app import collect

        once = collect.normalize_run_once({"partitions": ["a"], "worker": "夜の枠"})
        sweep = collect.asked_for_run(
            collect.Sweep(
                name="整理", prompt="", interval_minutes=60, enabled=True,
                backend="antigravity", model="gemini-3.8-flash-low", effort="",
            ),
            once,
        )

        assert sweep.worker == "夜の枠"
        assert sweep.backend is None

    def test_nothing_written_means_an_ordinary_run(self):
        from app import collect

        assert collect.normalize_run_once({}) is None
        assert collect.normalize_run_once(None) is None


class TestMakingTheMaterialSmaller:
    """**素材は毎回まるごと流れる。** 実測で 59.7 万件の収集が 434.8 MiB、
    1 回の焼きに 16 分かかり、そのうち 16 分が素材を作って流すところだった。
    """

    def test_the_opening_is_not_carried(self):
        """冒頭は本文の先頭の写し —— 焼く側が作れるので、乗せると 2 回流れる。"""
        from app import collect

        doc = collect._to_doc(
            {"title": "見出し", "body": "本文" * 50}, "2026-01-01T00:00:00+00:00", False
        )

        assert "opening" not in doc
        assert doc["body"]

    def test_the_length_travels_with_the_material(self, monkeypatch, tmp_path):
        """**数字を 2 つのイメージに置かない。** 長さは配る側が meta で運ぶ ——
        取り込みは別イメージなので、書き写すと片方だけ動かした日に静かにずれる
        （見出しの切り詰めが 2 か所にあって取り込みが丸ごと落ちた例がある）。
        """
        import json as json_mod

        from app import collect, notes

        item = collect.Collection(
            name="x", description="", prompt="", interval_minutes=60, enabled=False,
            backend=None, model=None, effort=None, web=False, cursor="",
            created_at="", updated_at="",
        )
        plan = {
            "diff": {"previous": 0, "removed": 0, "removed_titles": []},
            "rules": [], "alive": {}, "first_title": "見出し", "rows": 1, "limit": None,
        }

        line = next(iter(collect.bake_lines(
            item, {}, lambda: iter([]), [{"title": "見出し", "body": "本文"}], survey=plan
        )))

        assert json_mod.loads(line)["meta"]["opening_chars"] == notes.TITLE_MAX_CHARS * 4

    def test_a_tombstone_keeps_only_what_is_read(self):
        """墓標は消えずに残り続けるので、毎回の素材に丸ごと乗る。"""
        from app import collect, notes

        doc = {
            "title": "閉店した店",
            "body": "本文",
            "tags": ["食事処", notes.REMOVED_TAG],
            "extra": {
                "removed_reason": "2024 年に閉店",
                "removed_at": "2026-09-24T00:00:00+00:00",
                "removed_after_review": True,
                "url": "https://example.com/shop",
                "lat": 35.6,
                "lon": 139.7,
                "phone": "03-0000-0000",
                "address": "東京都千代田区…",
            },
        }

        slim = collect.slim_removed(doc)

        # **理由と URL は残す** —— URL は同じものが別の見出しで戻るのを止める鍵。
        # 目を通したあとで消えたかは、読み手が写しを消すかを決めるので残す。
        # **場所も残す** —— 閉店で消した店の近くに、同じ店の別の 1 件が残って
        # いないかを読む側が探すのに要る。電話や住所は誰も読まないので落とす
        assert set(slim["extra"]) == {
            "removed_reason", "removed_at", "removed_after_review", "url", "lat", "lon",
        }
        # **本文は残す**（印を外せば元の中身のまま戻せる、が墓標の約束）
        assert slim["body"] == "本文"

    def test_a_living_doc_is_untouched(self):
        from app import collect

        doc = {"title": "生きている店", "body": "本文", "tags": ["食事処"], "extra": {"lat": 35.6}}

        assert collect.slim_removed(doc) == doc
