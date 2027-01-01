"""CLI ブリッジ — Claude Code / Codex CLI を OpenAI 互換の口に見せる。

(ファイル名が `server.py` でないのは `ingest/server.py` と衝突するため。テストは
リポジトリ共通の pythonpath で app / ingest / bridge をまとめて読むので、名前は全体で一意にする。)

Chiezo の「使う」層(`app/answer.py`)が要求するのは OpenAI 互換の `/chat/completions` だけ
なので、ローカルの推論サーバでも Gemini でも同じ 1 本の口で扱える。ところが Claude Code と
Codex は HTTP ではなく CLI で、サブスクの枠で使うにはその CLI を通すしかない
(API キー経路は従量課金になり、定額で試すという目的から外れる)。
そこを埋めるのがこのブリッジで、受けた OpenAI 形式のリクエストを CLI の起動に変換する。

設計の要点:

- 別コンテナに置く。Chiezo 本体(`chiezo-app`)は数百 MB で動く前提があり、CLI を
  同居させるとその前提が崩れる。推論を同居させないのと同じ理由。
- 道具は CLI 自身に引かせる。Chiezo の MCP(`/mcp`)を CLI に繋ぐので、
  「検索して答える」の段取りはブリッジ側で組まない —— Claude Code も Codex も
  道具を自分で回すのが本業で、そこは任せたほうが上手い。Chiezo 側から見ると
  「1 回聞いたら答えが返る」ので、`rag` / `agent` の区別は関係なくなる。
- MCP は任意(`CHIEZO_BRIDGE_MCP_URL` を空にすると繋がない)。**Chiezo 専用の部品では
  なく、「CLI を OpenAI 互換の口に見せるサービス」として他のアプリからも使える** ——
  postgres を別コンテナで立てて複数のアプリが繋ぐのと同じ形。道具の要らない用途
  (プロンプトを渡して答えを受け取るだけ)では、繋がないほうが速く、余計なことをしない。
- 組み込みの道具は全部切る。ファイルの読み書きやシェルは、知識ベースに答えるのに
  要らないうえ危ない。CLI に渡すのは Chiezo の MCP だけにする。
- 認証情報は Chiezo が書き出した**自分の分の写し**から読む(`/credential/credential` を
  読み取り専用でマウント。設定 DB は全部の相手の鍵を持つので渡さない)。
  こうすると Chiezo の管理画面から登録できる —— chiezo-app に「トークンを返す口」を
  開けずに済むのが要点で、認証なしの LAN サービスにそんな口を足したくない。
  DB が無い・空のときは環境変数(`CLAUDE_CODE_OAUTH_TOKEN` / `CODEX_AUTH_JSON`)に落ちる。
  Antigravity だけは別 —— API キー方式が無く、コンテナ内で 1 回サインインした結果を
  HOME 配下のキャッシュから読む。HOME を書き込み可能なボリュームにバインドしてあれば、
  コンテナを作り直しても消えない。
  読むのは要求のたびなので、鍵を登録し直してもブリッジの再起動は要らない。
  イメージには何も焼かない。
  ただし Codex の auth.json は、登録された内容をそのまま書き戻してはいけない ——
  CLI がトークンを回した後だと、使用済みのもので更新をかけて失効する
  (`_seed_auth_file`)。書き込み可能なホームを渡して、回した結果を残すこと。
- ストリーミングは 1 チャンク。CLI の応答を待ち切ってから SSE に載せる。
  差分で流すには CLI ごとに `--output-format stream-json` / `--json` の解析が要り、
  2 つ分の解析を抱えるだけの価値がまだ無い(Chiezo 側は差分の粒度を問わない)。
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

import egress_env
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

log = logging.getLogger("chiezo.bridge")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

# 外へは中継(`egress_proxy.py`)越しに出す。CLI は子プロセスとして環境を受け継ぐので、
# ここで 1 回配れば全部に効く(`CHIEZO_BRIDGE_EGRESS` が無ければ何もしない)
if egress_env.apply():
    log.info("外へは中継越しに出ます(%s)", os.environ["HTTPS_PROXY"])

# どの CLI を包むか。イメージは 1 つで、立ち上げるときにこれで役割を決める
# (compose では chiezo-bridge-claude / chiezo-bridge-codex の 2 サービスに分ける)。
CLI = os.environ.get("CHIEZO_BRIDGE_CLI", "claude").strip().lower()
# Chiezo の MCP の URL。CLI はここから search / doc / filter … を引く。
# 空にすると MCP を繋がない(道具の要らない用途で使うとき)。
#
# **既定は `/mcp/knowledge`(生成の道具を出さない口)。** `/mcp` を向けると、
# Chiezo が絵を頼んだ相手が Chiezo に絵を頼み返す —— 1 枚頼んだだけで、
# 頼まれた側が依頼文を言い換えて別の相手へ投げ、こちらの依頼文もそのまま回した。
# 枠を余計に食ううえ、描く前に別の生成を待つので時間も伸びる。
# **道具を名前で絞れるのは claude だけ**(下の ALLOWED_TOOLS)で、codex と
# antigravity は起動時の `mcp add`(entrypoint.sh)で丸ごと繋がるため、**どの CLI にも効く
# つまみは接続先しか無い**。引数の形は CLI ごとに違う(codex は `--url`、agy は位置引数)。
# **末尾のスラッシュは必須。** 無いと本体側が 404 を返し、CLI によってはその手前の
# リダイレクトで落ちる —— 実測: Codex 0.154.0 は
# `MCP HTTP redirects for non-loopback hostnames require HTTPS` で接続を捨てた
# (以前の CLI は黙って辿っていたので、設定はそのままでも版が上がった日に道具が消える)。
# 渡された値にも足す —— 書き手はこの違いを知らないまま貼り付ける。
MCP_URL = os.environ.get(
    "CHIEZO_BRIDGE_MCP_URL", "http://chiezo-app:7010/mcp/knowledge/"
).strip()
if MCP_URL and not MCP_URL.endswith("/"):
    MCP_URL += "/"
# どのコミットのイメージが動いているか(Dockerfile が焼き込む)。
# **ブリッジは LAN に口を開けない**ので、動いている版を確かめる手段は
# 立ち上がりのログと `/health` しかない。空なら手元で焼いたもの。
BUILD_SHA = os.environ.get("CHIEZO_BRIDGE_BUILD_SHA", "").strip()
# 焼いた日時(ISO 8601)。**並べたときに新旧が読めるのはこちら** ——
# ハッシュは「手元のどのコミットか」を照合するための補助でしかない。
BUILD_TIME = os.environ.get("CHIEZO_BRIDGE_BUILD_TIME", "").strip()
# CLI に渡すモデル。空なら CLI の既定(サブスクの枠を無駄に食わないよう明示するのが望ましい)。
MODEL = os.environ.get("CHIEZO_BRIDGE_MODEL", "").strip()
# 1 回の呼び出しの上限秒数。CLI は道具を何度も引くので推論サーバより長くなる。
# 既定は 3600 秒 —— 呼ぶ側(chiezo-app の CHIEZO_ANSWER_TIMEOUT、既定 3660)より
# 1 分短くして、切れたときに向こうの ReadTimeout ではなくこちらの 504(理由つき)が
# 画面に届くようにする。
# 300 秒だった頃は web 検索を伴う調査が「timed out after 300s」で日常的に落ちていた。
# **840 秒でも足りなかった。** 外を当たって漏れを探す回は 1 区画 6〜14 分かかり、
# 本番で 5 区画のうち 4 区画ぶんが返ったあとに 5 区画目が時間切れになった ——
# **打ち切っても枠は食っており、残るものが何も無い**。走っているなら待つほうが得。
# **そのぶん、暴走したときに止める手段が要る**(chiezo 側の「止める」。
# 繋ぎが切れたらこちらも CLI を殺す。`_spawn`)。
# agy は自前の待ち時間(--print-timeout、既定 5 分)も持つので、build_command が
# ここで決めた上限を渡して二重の締め切りにならないようにする。
TIMEOUT = float(os.environ.get("CHIEZO_BRIDGE_TIMEOUT", "3600") or 3600)
# 名乗るモデル名(`/v1/models` と応答の model に載る。Chiezo の見出しがこれを出す)。
MODEL_LABEL = os.environ.get("CHIEZO_BRIDGE_MODEL_LABEL", "").strip() or (
    MODEL
    or {
        "claude": "Claude Code CLI",
        "codex": "Codex CLI",
        "antigravity": "Antigravity CLI",
    }.get(CLI, CLI)
)
# 会話ごとに選べるモデルの一覧(`/v1/models` で名乗る)。
#
# CLI には一覧を出す口が無い(agy だけ `agy models` を持つが、サインイン済みでないと
# 何も返さない)ので、ここに持つ。確かめていない ID を並べない ——
# 画面には出るのに選ぶと必ず失敗する選択肢になるため。codex と antigravity を
# 空にしてあるのはそれが理由で、入れたい場合は CHIEZO_BRIDGE_MODELS で渡す。
#
# 先頭は「何も選ばなかったときに使われるもの」に揃える。 Chiezo の見出しは
# 一覧の先頭を名乗るので、ここがずれると使っていないモデル名が画面に出る。
# claude の既定は `claude-sonnet-5`(実測)なので sonnet が先頭。
DEFAULT_MODELS = {
    "claude": ("sonnet", "fable", "opus", "haiku"),  # claude --help のエイリアス（4 つとも実測）
    "codex": (),
    "antigravity": (),
}
# CLI の実行ファイル名。ヘルプを読むのに使う(`agy` だけ名前が違う)。
CLI_COMMAND = {"claude": "claude", "codex": "codex", "antigravity": "agy"}.get(CLI, CLI)
# モデルの一覧を出すコマンド。**持っているのは Antigravity だけ**(実測) ——
# claude は `models` サブコマンドが無く(`error: unknown command 'models'`)、
# codex もサブコマンドに無い(0.147.0 の `--help` で確認)。
# codex は代わりに置き場のファイルから読む(`_codex_catalog`)。
MODEL_LIST_CMD = {"antigravity": ["agy", "models"]}.get(CLI, [])

# 手で渡された一覧(あれば最優先)。空なら CLI に聞き、それも駄目なら上の控え。
GIVEN_MODELS = tuple(
    m.strip()
    for m in os.environ.get("CHIEZO_BRIDGE_MODELS", "").split(",")
    if m.strip()
)
# CLI から聞き取った一覧。**起動時に 1 回だけ聞く**(`_probe_cli`)。
# 聞かれたときに聞きに行かないのは、**CLI を 1 本ずつしか動かせない**から ——
# 会話が走っている最中に聞くと、30 秒待って断られる(`cli_slot`)。
# 見たいのはまさに何かを走らせている最中なので、答えは先に持っておく。
_FOUND_MODELS: tuple[str, ...] = ()

# 畳んだ名前の区切り。**Antigravity の slug と同じ形**にしてある
# (`gemini-3.8-flash-high`)—— 相手ごとに書き方が違うと、頼む側が読み替えることになる。
FOLD_SEP = "-"

# **もともと slug に段が埋まっている CLI。** ここは畳まないし、解きもしない ——
# 畳むと `gemini-3.8-flash-high-high` になり、解くと存在しないモデル
# (`gemini-3.8-flash`)を CLI へ渡すことになる。
SLUG_CARRIES_EFFORT = {"antigravity"}

# 選べるエフォート(考える量)。 CLI ごとに受け付ける段階が違う。
#
# CLI は値を検証しない —— claude は `--effort bogus` をエラーにも警告にもせず、
# 黙って既定で動く(実測)。打ち間違いに気づけないので、ここに無い値は 400 で返す。
DEFAULT_EFFORTS = {
    "claude": ("low", "medium", "high", "xhigh", "max"),  # claude --help（5 つとも実測）
    "antigravity": ("low", "medium", "high", "xhigh", "max"),  # agy --help（1.3.5 で 5 つ）
    "codex": (),  # 置き場のファイルから読む（`_codex_catalog`）。無ければ選ばせない
}
GIVEN_EFFORTS = tuple(
    e.strip().lower()
    for e in os.environ.get("CHIEZO_BRIDGE_EFFORTS", "").split(",")
    if e.strip()
)
# CLI のヘルプから読み取った段階。**読めなければ空**にして控えへ落ちる ——
# ヘルプの文面が変わったときに、黙って「選べない」になるほうが、
# 実在しない段階を並べるより害が小さい。
_FOUND_EFFORTS: tuple[str, ...] = ()
# もう聞いたか。**1 回取れたら聞き直さない**(版が上がるのは再起動のとき)
_PROBED = False


def models_now() -> tuple[str, ...]:
    """いま名乗るモデルの一覧。手渡し > CLI の答え > コードの控え。

    **考える量を名前に畳んで名乗る**(`_folded`)。Antigravity が元からそうで
    (`gemini-3.8-flash-high`)、こちらだけ 2 つの欄に分かれていた —— 頼む側は
    **相手ごとに欄の数が変わる**ことになり、通らない組み合わせも作れた
    (codex は最上位のモデルしか `max` を受けない)。
    """
    return _folded(GIVEN_MODELS or _FOUND_MODELS or DEFAULT_MODELS.get(CLI, ()))


def _folded(models: tuple[str, ...]) -> tuple[str, ...]:
    """モデル × 考える量。**段を持たない CLI ではそのまま**。

    **素の名前も残す。** 畳んだ名前しか出さないと、「考える量は CLI の既定でよい」を
    選べなくなる —— どれか 1 つを選ばされるのは、既定に任せるのとは別のこと。

    **codex はモデルごとに受ける段が違う**(最上位だけが `max` を受ける)ので、
    控えから 1 件ずつ引く。引けなければ全部に同じ段を並べる。
    """
    levels = efforts_now()
    if not models or not levels or CLI in SLUG_CARRIES_EFFORT:
        return models
    per_model = _efforts_per_model()
    out: list[str] = []
    for model in models:
        out.append(model)
        out += [f"{model}{FOLD_SEP}{e}" for e in per_model.get(model, levels)]
    return tuple(out)


def _efforts_per_model() -> dict[str, tuple[str, ...]]:
    """モデルごとに受ける段(分からなければ空の辞書)。いまは codex だけが持つ。"""
    if CLI != "codex":
        return {}
    out = {}
    for entry in _codex_catalog():
        slug = str(entry.get("slug") or "")
        levels = tuple(
            str(e["effort"]) for e in (entry.get("supported_reasoning_levels") or [])
            if e.get("effort")
        )
        if slug and levels:
            out[slug] = levels
    return out


def split_model(name: str) -> tuple[str, str]:
    """畳んだ名前を、モデルと考える量に解く。畳んでいなければ考える量は空。

    **末尾が段の名前でも、それが実在するモデルならそちらを優先する** ——
    Antigravity の slug は元から段で終わる(`gemini-3.8-flash-high`)ので、
    解いてしまうと存在しないモデル(`gemini-3.8-flash`)を CLI へ渡すことになる。
    """
    if CLI in SLUG_CARRIES_EFFORT:
        return name, ""
    # **分ける前に控えを埋める**(`_fill_from_codex_catalog`)。立ち上げ直後で
    # 空のままだと、畳んだ名前がそのままモデル名として CLI へ渡る
    _fill_from_codex_catalog()
    if name in set(GIVEN_MODELS or _FOUND_MODELS or DEFAULT_MODELS.get(CLI, ())):
        return name, ""
    head, sep, tail = name.rpartition(FOLD_SEP)
    # **そのモデルが受ける段でも解く**(`_efforts_per_model`)。`efforts_now` は
    # どのモデルでも通る段だけなので、上位のモデルだけが受ける段(`max` など)は
    # そちらに無い —— 畳んで名乗っておきながら、選ばれると解けずに丸ごと渡していた
    if sep and head and (tail in efforts_now() or tail in _efforts_per_model().get(head, ())):
        return head, tail
    return name, ""


def efforts_now() -> tuple[str, ...]:
    """いま名乗る考える量。手渡し > CLI の答え > コードの控え。"""
    if not GIVEN_EFFORTS:
        _fill_from_codex_catalog()
    return GIVEN_EFFORTS or _FOUND_EFFORTS or DEFAULT_EFFORTS.get(CLI, ())


def _fill_from_codex_catalog() -> None:
    """codex の控え(`models_cache.json`)から、**空いている一覧だけ**をその場で埋める。

    **立ち上げの聞き取り(`_probe_cli`)を待たない。** あちらは CLI が空いている
    ときしか聞かないので、立ち上がった直後に会話が来ると飛ばされ、そのあいだ
    一覧は空のまま —— 考える量が 1 つも無いと畳んだ名前を解けず、
    `gpt-5.6-sol-medium` がそのままモデル名として渡って 400 で断られた(本番で起きた)。
    **ファイルを読むだけ**なので CLI は起こさず、枠も使わない。
    控えがまだ無ければ何もしない(聞き取りのほうが取り直させる)。
    """
    global _FOUND_MODELS, _FOUND_EFFORTS
    if CLI != "codex" or (_FOUND_MODELS and _FOUND_EFFORTS):
        return
    catalog = _codex_catalog()
    if not catalog:
        return
    if not _FOUND_MODELS:
        _FOUND_MODELS = tuple(str(m["slug"]) for m in catalog)
    if not _FOUND_EFFORTS:
        _FOUND_EFFORTS = _catalog_efforts(catalog)

# CLI に許す道具。既定は Chiezo の MCP だけ。書き込み(remember)まで止めたいときは
# ここを `mcp__chiezo__search mcp__chiezo__doc …` のように絞る。
ALLOWED_TOOLS = os.environ.get("CHIEZO_BRIDGE_ALLOWED_TOOLS", "mcp__chiezo").strip()

# 組み込みの道具は**許すものだけを名指しする**(`--tools`)。
#
# 以前は塞ぐ側の一覧(`--disallowed-tools`)を `bypassPermissions` と組み合わせていたが、
# **一覧に無い道具は全部通っていた** —— Grep・Glob のような読む道具が抜けていて、
# 頼み方ひとつで、マウントしてある設定 DB(全相手の鍵)や `/proc/self/environ`
# (CLAUDE_CODE_OAUTH_TOKEN)を読めた。組み込みは CLI の版が上がるたびに増えるので、
# 塞ぐ側の一覧はいつか必ず取りこぼす。
#
# `--tools` は組み込みの一覧しか受け付けず、MCP の道具は別枠で残る。
# **ToolSearch だけは残す** —— MCP の道具はここから読み込まれるので、`--tools ""` で
# 組み込みを全部切ると MCP まで引けなくなる(以前それで道具が黙って消えていた)。
# 実測(claude 2.1.281): `--tools ToolSearch` で起動時の道具は ToolSearch と
# mcp__chiezo__* だけになり、MCP は引けた。
BASE_TOOLS = ("ToolSearch",)

# web 検索を頼まれたときだけ開ける道具。
# 引く先は Chiezo の SearXNG ではなく CLI の提供元の検索なので、既定では閉じたまま
# にして、要求ごとに開ける（会話画面の 🌐 トグルがこれを送る）。
WEB_TOOLS = ("WebSearch", "WebFetch")


def tools_for(web: bool) -> str:
    """今回使える組み込みの道具(`--tools` に渡す)。web 検索を頼まれたぶんだけ足す。"""
    names = list(BASE_TOOLS) if MCP_URL else []
    if web:
        names += WEB_TOOLS
    return ",".join(names)


def allowed_for(web: bool) -> str:
    """確認なしで使ってよい道具(`--allowed-tools`)。これ以外は `dontAsk` が断る。"""
    names = [n for n in re.split(r"[,\s]+", ALLOWED_TOOLS) if n] if MCP_URL else []
    if web:
        names += WEB_TOOLS
    return ",".join(names)


MCP_CONFIG_PATH = "/tmp/chiezo-mcp.json"

# 管理画面で登録された認証情報の写し。chiezo-app が登録のたびに
# `<state>/bridge/<相手>/credential` へ書き出し、compose はそのディレクトリだけを
# `/credential` に読み取り専用でマウントする(app/settings_store.py の
# `export_bridge_credential` との約束)。
#
# **設定 DB そのものは渡さない。** あそこには全部の相手の鍵が入っていて、このコンテナで
# 動くのは道具を持ったエージェントなので、頼み方ひとつで読まれうる。
CREDENTIAL_FILE = os.environ.get("CHIEZO_BRIDGE_CREDENTIAL_FILE", "/credential/credential")
# 以前の置き方(設定 DB を `/state` に丸ごとマウント)。写しが無いときだけ見る ——
# compose を更新する前のブリッジを、更新した日に止めないため。新しく立てるなら使わない。
STATE_DB = os.environ.get("CHIEZO_BRIDGE_STATE_DB", "/state/settings.db")

# Linux の単一引数の長さ上限(MAX_ARG_STRLEN = 32 ページ = 128KiB)。少し余裕を見る。
# agy はプロンプトを引数で取るので、これを超えるぶんはファイル経由に切り替える(下記)。
MAX_ARG_BYTES = 120 * 1024

# 長いプロンプトを agy へ渡すときの言い方。中身は書かず、読む先だけを伝える。
# agy は標準入力からプロンプトを読めず(`-p` は値を必須とし、`-p -` は "-" を
# プロンプトそのものとして扱う)、プロンプトを取るファイル用のフラグも無い。
# 残るのは「ファイルに置いて、道具で読ませる」だけ。
LONG_PROMPT_INSTRUCTION = (
    "{path} を読み、その中の指示にだけ従って回答してください。"
    "ファイルを読んだことには触れず、指示への回答だけを出力してください。"
)


# 起動したときに環境変数で渡されていた認証情報。**起動時に控えておく** ——
# claude は登録された値を `apply_credential` が同じ環境変数へ置くので、あとから読むと
# 「compose で渡された値」と「前に登録されていた値」の見分けが付かない。登録を消しても
# 前の値が環境変数に残り、長期トークンのまま走り続けていた(サインインに切り替わらない)。
_ENV_CREDENTIAL = os.environ.get(
    {
        "claude": "CLAUDE_CODE_OAUTH_TOKEN",
        "codex": "CODEX_AUTH_JSON",
    }.get(CLI, ""), ""
).strip()


def stored_credential() -> str:
    """管理画面から登録された認証情報。無ければ環境変数へ落ちる。

    要求のたびに読む(起動時に固めない)ので、管理画面で登録し直しても再起動が要らない。
    読む順は 写し(CREDENTIAL_FILE)→ 以前の設定 DB(マウントされていれば)→ 起動時の環境変数。
    """
    fallback = _ENV_CREDENTIAL
    if value := _read_text(CREDENTIAL_FILE).strip():
        return value
    if not os.path.exists(STATE_DB):
        return fallback
    try:
        # 読み取り専用で開く(マウントも ro だが、WAL の副作用でファイルを作らないため)。
        conn = sqlite3.connect(f"file:{STATE_DB}?mode=ro", uri=True, timeout=5.0)
        try:
            row = conn.execute(
                "SELECT credential FROM provider_settings WHERE provider = ?", (CLI,)
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as e:
        log.warning("認証情報を DB から読めませんでした(%s): %s", STATE_DB, e)
        return fallback
    return (row[0] if row and row[0] else "").strip() or fallback


def apply_credential() -> str:
    """認証情報を CLI が読める形に置く。置けなければ理由を返す(空なら成功)。

    Claude は環境変数、Codex は認証ファイルを見るので、置き方が違う。
    """
    if CLI == "antigravity":
        # API キー方式が無く、置くものが無い(サインイン結果は HOME のキャッシュにある)。
        return ""
    value = stored_credential()
    if not value and CLI == "claude":
        # **登録が無ければ、コンテナ内のサインイン結果に任せる**(antigravity と同じ形)。
        # 断らないのは、**登録できるものとサインインでできることが違う**ため ——
        # `claude setup-token` の長期トークンは推論だけに絞られていて、枠のパネルを
        # 出せない(実測: `/usage` が締めの集計を返す)。枠まで欲しいなら、
        # コンテナの中で 1 回サインインするほうを選べる必要がある。
        # **サインインもしていなければ CLI 自身が断る**(`Not logged in · Please run
        # /login` が返り、`is_error` で捕まる)ので、ここで先回りして断らない。
        # **前に登録されていた値は外す** —— 残すと CLI はそちらを優先し、サインインを使わない
        os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        return ""
    if not value:
        return (
            f"{CLI} の認証情報が未登録です。"
            "Chiezo の管理画面(/admin の「話す相手」)で登録してください"
        )
    if CLI == "claude":
        os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = value
        return ""
    if CLI == "codex":
        _seed_auth_file(value)
        return ""
    return f"未対応の CHIEZO_BRIDGE_CLI: {CLI}"


def _codex_home() -> str:
    return os.environ.get("CODEX_HOME", "/srv/bridge/.codex")


def _read_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def _seed_auth_file(value: str) -> None:
    """登録された認証情報を Codex の auth.json へ「種」として置く。

    上書きしてよいのは、ファイルがまだ無いときと、管理画面で登録し直したときだけ。
    既にあるものへ DB の値を書き戻してはいけない —— access token が切れると Codex は
    refresh token で更新をかけ、相手はそのたびに refresh token を回転させて古いほうを
    無効にする。回転後の auth.json を登録時の内容へ戻すと、次の更新が使用済みの
    refresh token で走り、盗用とみなされて一連の権限ごと失効する
    (`Your refresh token has already been used to generate a new access token.`)。
    こうなるとサインインし直すまで戻らない。

    「登録し直したか」はファイルの中身との比較では判断できない(回転で中身は変わる)ので、
    最後に流し込んだ DB の値の指紋を隣に残して、そちらと突き合わせる。
    残すのはハッシュだけで、トークンそのものは書かない。
    """
    home = _codex_home()
    os.makedirs(home, mode=0o700, exist_ok=True)
    path = os.path.join(home, "auth.json")
    seed_path = os.path.join(home, ".credential-seed")
    seed = hashlib.sha256(value.encode("utf-8")).hexdigest()

    if os.path.exists(path):
        if _read_text(seed_path).strip() == seed:
            # 流し込んだのと同じものが登録されている。ファイルは CLI のものなので触らない。
            return
        if _read_text(path) == value:
            # 指紋を残す前の版から上がってきた場合。中身は同じなので指紋だけ付ける。
            _write_seed(seed_path, seed)
            return
    with open(path, "w", encoding="utf-8") as f:
        f.write(value)
    os.chmod(path, 0o600)
    _write_seed(seed_path, seed)
    log.info("認証情報を %s へ置きました", path)


def _write_seed(seed_path: str, seed: str) -> None:
    with open(seed_path, "w", encoding="utf-8") as f:
        f.write(seed)
    os.chmod(seed_path, 0o600)


# 認証情報をホーム配下に持つ CLI。CLI 自身が中身を書き換える(トークンの回転)。
# claude は登録の有無で変わるので `_rotates` で見る。
ROTATING_CREDENTIAL = frozenset({"codex", "antigravity"})


def _rotates() -> bool:
    """この CLI の認証情報が、走るたびに回りうるか。

    **claude は登録が無いときだけ回る。** 登録した長期トークンは環境変数で受け取るので
    回らないが、コンテナの中でサインインしたぶんはホームに置かれ、codex と同じく
    更新のたびに回る。並行に走らせていた頃、2 本が同時に期限切れに当たって
    `OAuth session expired and could not be refreshed` で失効し、サインインし直すまで
    会話も枠の確認も全部落ちた。
    """
    if CLI in ROTATING_CREDENTIAL:
        return True
    return CLI == "claude" and not stored_credential()

# CLI の起動を 1 本ずつにする枠。理由は 2 つ。
#
# 認証情報が回るため。2 本が同時に走り、どちらも access token の期限切れに当たると、
# 同じ refresh token で更新をかける。相手は 1 本目で回転させて古いほうを無効にするので、
# 2 本目は使用済みのトークンを出すことになり、盗用とみなされて一連の権限ごと失効する
# (`_seed_auth_file` を参照)。サインインし直すまで戻らないので、待たせてでも避ける。
#
# もう 1 つは画像の保存先。内蔵ツールは共有の保存先($CODEX_HOME/generated_images)へ
# 置くことがあり、同時に走らせると「どれがこの実行のものか」が mtime では決まらない
# —— 実際に 4 件を同時に頼んで、4 件とも同じ絵が返った。
#
# 認証情報を環境変数で受け取る CLI(長期トークンを登録した claude)は回転しないので、
# 待たせない(素通りする)。
_CLI_LOCK = asyncio.Lock()
# 枠が空くのを待っている呼び出しの数(`/health` の `waiting`)。**1 本ずつしか通さないので、
# 前の 1 本が長いと後ろは何も言わずに待つ** —— 外からは「終わらない」に見えていた
_WAITING = 0

# 枠が空くのを待つ上限。会話は待たせる(いつ終わるか分からないが、失敗させるよりよい)が、
# 枠の確認のような短い問い合わせは待ち続けない —— 長い会話の後ろに並ぶと、
# 画面が数分固まったまま何も言わないことになる。
LOCK_WAIT = 30.0


@asynccontextmanager
async def cli_slot(wait: float | None = None) -> AsyncIterator[None]:
    """CLI を 1 本ずつ走らせる枠。要らない相手は素通りする。"""
    global _WAITING
    if not _rotates():
        yield
        return
    _WAITING += 1
    try:
        await asyncio.wait_for(_CLI_LOCK.acquire(), timeout=wait)
    except TimeoutError:
        raise HTTPException(
            503, {"error": f"{CLI} は別の呼び出しを実行中です(認証情報の更新が競合するため"
                           f" 1 本ずつ動かしています)。しばらく待って試してください"},
        ) from None
    finally:
        _WAITING -= 1
    try:
        yield
    finally:
        _CLI_LOCK.release()


async def _probe_cli() -> None:
    """CLI へ「何が選べるか」を聞き、控えておく。**1 回取れたらもう聞かない**。

    **空いているときにしか聞かない。** CLI は 1 本ずつしか動かせない
    (`cli_slot`。認証情報が回る相手では、2 本同時に走ると権限ごと失効しうる)ので、
    走っている最中に割り込むと会話を待たせることになる —— ここで待つ価値は無い。
    取れなければ控えを返し、次に聞かれたときにまた試す。

    **取れなくても止めない。** コードの控えに落ちるだけで、名乗れないよりずっとよい。
    """
    global _PROBED, _FOUND_MODELS, _FOUND_EFFORTS
    if _PROBED or _CLI_LOCK.locked():
        return
    _PROBED = True
    # 認証情報を置いてから聞く(置く前だと、どの CLI も「サインインして」としか言わない)
    apply_credential()
    with suppress(Exception):
        _FOUND_MODELS = await _ask_models()
    with suppress(Exception):
        _FOUND_EFFORTS = await _ask_efforts()
    if not _FOUND_MODELS and not _FOUND_EFFORTS:
        # 1 つも取れなかった(CLI が居ない・サインイン前)。次に聞かれたらまた試す
        _PROBED = False
    elif MODEL_LIST_CMD and not _FOUND_MODELS:
        # **一覧を出せる CLI で一覧だけ取れなかったときも、次に聞かれたらまた試す。**
        # 段階が読めたからと「聞き終えた」にすると、一覧は控えのまま二度と取り直されない
        # (起動直後の 1 回だけ読み損ねて、Argon がずっと選べなかった)
        _PROBED = False
    log.info(
        "bridge can offer: models=%s efforts=%s",
        ",".join(models_now()) or "(なし)", ",".join(efforts_now()) or "(なし)",
    )


def _codex_catalog() -> list[dict]:
    """codex が自分で落としてくるモデルの控えを読む(`models_cache.json`)。

    codex には一覧を出すコマンドが無いが、置き場($CODEX_HOME)にサーバーから取った
    一覧が置かれる —— slug・画面に出してよいか・受け付ける考える量が入っている。
    **CLI を起こさずに読める**ので、枠も食わず、待ち時間も無い。

    `visibility` が `list` のものだけを拾う。残りは内部用(自動レビュー等)で、
    選ばせても意味が無い。並びは `priority` の昇順 —— 先頭が既定のモデルになる。
    """
    path = os.path.join(_codex_home(), "models_cache.json")
    try:
        with open(path, encoding="utf-8") as f:
            found = json.load(f).get("models") or []
    except (OSError, ValueError, AttributeError):
        return []
    listed = [
        m for m in found
        if isinstance(m, dict) and m.get("slug") and m.get("visibility") == "list"
    ]
    listed.sort(key=lambda m: m.get("priority") or 0)
    return listed


def _catalog_efforts(catalog: list[dict]) -> tuple[str, ...]:
    """控えから、**どのモデルでも通る段階**だけを並べる。

    codex は考える量をモデルごとに持つ(最上位だけが max を受ける、など)。
    ブリッジは相手ごとに 1 本の一覧しか名乗れないので、全部のモデルが受ける段階に
    絞る —— こうすると、並んだ候補はどのモデルと組み合わせても通る。
    緩めて union にすると、モデルを選び直した拍子に通らない組み合わせができる。
    """
    levels = [
        [str(e["effort"]) for e in (m.get("supported_reasoning_levels") or []) if e.get("effort")]
        for m in catalog
    ]
    if not levels or not all(levels):
        return ()
    shared = set(levels[0]).intersection(*levels[1:])
    # 並びは先頭のモデルのものに揃える(控えは弱い順に並んでいる)
    return tuple(e for e in levels[0] if e in shared)


# codex に控えを取り直させるときのモデル名。**存在しない名前を渡す**(下の
# `_warm_codex_catalog`)。実在する名前を書くと、その名前で 1 往復ぶん枠を使う。
CATALOG_PROBE_MODEL = "chiezo-probe-not-a-model"

# 控えを取り直させるのは 1 回だけ。取れなかったとき(サインイン前・CLI が居ない)に
# 聞かれるたび codex を起こすと、画面を開くだけで何本も立ち上がる。
_CATALOG_WARMED = False


async def _warm_codex_catalog() -> None:
    """codex に `models_cache.json` を取り直させる。**会話はさせない**。

    あの控えは **codex がセッションを立ち上げるときに取りに行く**もので、
    一度も走らせていない置き場には無い —— 作り直したコンテナで「codex だけ
    モデルが選べない」のはこれが理由だった(1 回使えば出る、では順序が逆)。
    `doctor` も `login status` も `app-server` も取りに行かない(どれも実測)。

    **存在しないモデル名で 1 回起こす。** 控えを取る段は立ち上げにあるので先に
    済み、そのあとの呼び出しは相手が 400 で弾く —— 生成は走らないので枠を使わない
    (実測で 2 秒・終了コード 1)。実在する名前を書くと、そこで 1 往復ぶん使う。

    **取れなくても止めない。** 次に聞かれたときはコードの控えに落ちるだけで、
    codex を使えば普通に書かれる。
    """
    global _CATALOG_WARMED
    if _CATALOG_WARMED or _codex_catalog():
        return
    if apply_credential():
        # 認証情報を置けない = 起こしても取れない。**印は立てない**ので、
        # 管理画面から登録したあとに聞かれれば、そこで取りに行く
        return
    _CATALOG_WARMED = True
    with suppress(Exception):
        await _run_text([
            "codex", "exec", "--skip-git-repo-check", "--ephemeral",
            "-s", "read-only", "-c", 'approval_policy="never"',
            # **プロンプトは引数で渡す**(`-` は標準入力から読む形で、
            # `_run_text` は標準入力を閉じている)。中身は相手まで届かない
            "-m", CATALOG_PROBE_MODEL, "x",
        ])
    log.info("codex catalog after warming: %d 件", len(_codex_catalog()))


async def _ask_models() -> tuple[str, ...]:
    """CLI に一覧を聞く。**聞けるのは Antigravity だけ**(実測)。

    - `agy models` …… `<slug><空白><表示名>` が 1 行 1 件
    - `claude` …… `models` サブコマンドが無い(`error: unknown command 'models'`)
    - `codex` …… サブコマンドに `models` が無い(0.149.0 の `--help` で確認)。
      代わりに置き場のファイルを読む(`_codex_catalog`)
    """
    if CLI == "codex":
        await _warm_codex_catalog()
        return tuple(str(m["slug"]) for m in _codex_catalog())
    if not MODEL_LIST_CMD:
        return ()
    return _parse_models(await _run_text(MODEL_LIST_CMD))


def _parse_models(out: str) -> tuple[str, ...]:
    """`<slug><空白><表示名>` が 1 行 1 件。**飾りの行は拾わない**。

    拾うと、選ぶと必ず失敗する候補が画面に並ぶ。slug は英小文字・数字・
    ハイフン・ドットだけ(実測)。

    **区切りは空白の種類を問わない。** agy 1.4.0 は slug と表示名のあいだをタブで
    区切る(頭に `Fetching available models...` の行も付く)。半角空白だけで切っていた
    頃は行がまるごと 1 語になって全部捨てられ、一覧が空のまま控えに落ちていた
    (Argon が選べなかった)。
    """
    found = [
        slug for line in out.splitlines()
        if (words := line.split())
        and re.fullmatch(r"[a-z0-9][a-z0-9.\-]*", slug := words[0])
    ]
    return tuple(dict.fromkeys(found))


# ヘルプに書かれた段階(`--effort` の説明の括弧)。claude は
# `(low, medium, high, xhigh, max)` とカンマで、agy は `(low|medium|high|max)` と
# 縦棒で並べる(どちらも実測。agy 1.2.10 / 1.2.14)。**縦棒の形を読めずにいた頃は
# agy の段がいつも空**で、モデルの一覧も取れない環境では「まだ聞けていない」扱いの
# まま、聞かれるたびに CLI を 2 回走らせていた(1 回 3 秒近く)
_EFFORT_HELP_RE = re.compile(r"--effort[^\n]*\n?[^(]{0,200}\(([a-z,|\s]+)\)")


async def _ask_efforts() -> tuple[str, ...]:
    """CLI から段階を読む。**読めなければ空**(控えへ落ちる)。

    codex は置き場の控えに段階が書いてある(`_catalog_efforts`)。
    claude と agy は一覧を出す口が無いので、ヘルプの文面が頼り ——
    **書き方が変われば静かに空になる**が、実在しない段階を並べるより害が小さい
    (CLI は値を検証せず、黙って既定で動く)。
    """
    if CLI == "codex":
        return _catalog_efforts(_codex_catalog())
    return _parse_efforts(await _run_text([CLI_COMMAND, "--help"]))


def _parse_efforts(out: str) -> tuple[str, ...]:
    """`--effort <level>` の説明の括弧から段階を読む。読めなければ空。"""
    found = _EFFORT_HELP_RE.search(out)
    if not found:
        return ()
    return tuple(
        part.strip() for part in re.split(r"[,|]", found.group(1))
        if re.fullmatch(r"[a-z]+", part.strip())
    )


async def _run_text(cmd: list[str]) -> str:
    """短い問い合わせを 1 本走らせて、標準出力を読む(枠は取る)。

    **モデルを呼ばないコマンドだけ**をここへ通すこと —— 会話を 1 往復させると
    確かめるたびにサブスクの枠を食う(`AUTH_CHECK` と同じ約束)。
    """
    async with cli_slot(LOCK_WAIT):
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=PROBE_TIMEOUT)
        except (TimeoutError, asyncio.CancelledError):
            # **待つのをやめたら、相手も終わらせる。** 裏で聞いている最中に
            # 止められることがある(立ち上がりの途中で落としたとき)ので、
            # 置き去りにすると CLI が 1 本残り、見ている者のいないまま動き続ける
            proc.kill()
            with suppress(Exception):
                await proc.wait()
            raise
    return (out or b"").decode("utf-8", errors="replace")


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Claude Code に渡す MCP 設定は起動時に書く(Codex は entrypoint.sh が config へ入れる)。
    if CLI == "claude" and MCP_URL:
        _write_mcp_config()
    # 何が選べるかは**立ち上がってすぐ、裏で聞いておく**。聞かれてから聞きに行くと、
    # 最初に画面を開いた人が CLI の起動ぶん(実測で数秒)待つことになる ——
    # しかも待った末に返るのは同じ答えなので、待たせる意味が無い。
    # 裏へ回すのは、CLI が居ない・サインイン前のときに立ち上がりごと止めないため。
    probe = asyncio.create_task(_probe_cli())
    log.info("bridge ready: cli=%s model=%s mcp=%s build=%s",
             CLI, MODEL_LABEL, MCP_URL or "(繋がない)", BUILD_SHA or "(不明)")
    try:
        yield
    finally:
        probe.cancel()


app = FastAPI(title="Chiezo CLI bridge", lifespan=lifespan)


class Message(BaseModel):
    role: str
    content: str | None = None


class ChatRequest(BaseModel):
    messages: list[Message]
    model: str | None = None
    # OpenAI 互換の名前で受ける（Chiezo はこれを送る）。CLI の --effort に直す。
    reasoning_effort: str | None = None
    # CLI 自身の web 検索を許すか。 OpenAI 互換に対応する項目が無いので独自に足す
    # （既定は塞いだまま。会話画面の 🌐 トグルがこれを送る）。
    chiezo_web: bool = False
    # 道具を引く往復の上限。 ここが総コストの上限になる（銘柄や質問が増えても
    # ここから先には伸びない）ので、要求ごとに決められるようにする。
    chiezo_max_turns: int | None = None
    # この 1 回の上限秒数。 起動時の CHIEZO_BRIDGE_TIMEOUT より短くも長くもできる
    # —— 同じブリッジを、数十秒で返ってほしい会話と、数分かかる調査の両方で使うため。
    chiezo_timeout: float | None = None
    stream: bool = False
    # OpenAI 互換の相手が送ってくる他のフィールドは受け取って捨てる
    # (CLI に渡せる対応物が無いため)。知らない項目で 422 にしない。
    model_config = {"extra": "allow"}


def build_prompt(messages: list[Message]) -> str:
    """OpenAI の messages を CLI に渡す 1 本のテキストにする。

    CLI に「会話」の器は無いので、役割を見出しにして 1 本に畳む。system は先頭にまとめる
    —— Chiezo は抜粋(根拠)を system に載せるので、そこが埋もれると答えが根拠から離れる。
    """
    system = [m.content.strip() for m in messages if m.role == "system" and (m.content or "").strip()]
    turns = []
    for m in messages:
        text = (m.content or "").strip()
        if not text or m.role == "system":
            continue
        label = {"user": "ユーザー", "assistant": "あなた（過去の発言）"}.get(m.role, m.role)
        turns.append(f"## {label}\n{text}")

    parts = []
    if system:
        parts.append("\n\n".join(system))
    if turns:
        parts.append("\n\n".join(turns))
    return "\n\n---\n\n".join(parts) or "(空の依頼)"


def _write_mcp_config() -> None:
    """Claude Code に渡す MCP 設定を書く(Codex は entrypoint.sh が config に入れる)。"""
    config = {"mcpServers": {"chiezo": {"type": "http", "url": MCP_URL}}}
    with open(MCP_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False)


def resolve_model(requested: str | None) -> str:
    """今回使うモデル名。空なら CLI の既定に任せる。

    `-` で始まる名前は弾く。 引数として渡すので、そのままだと CLI のフラグとして
    解釈される（`--dangerously-…` のような指定を外から注ぎ込まれかねない）。
    一覧に無い名前は通す —— CLI は正式名（`claude-fable-5` など）も受け付けるし、
    Chiezo 以外から使うこともあるため。間違っていれば CLI のエラーがそのまま返る。
    """
    name = (requested or "").strip()
    # Chiezo は選ばれていないとき見出しの名前をそのまま送ってくることがある。
    if not name or name == MODEL_LABEL or name == "chiezo":
        return MODEL
    if name.startswith("-"):
        raise HTTPException(400, {"error": f"モデル名に使えない文字で始まっています: {name[:40]}"})
    return name


def resolve_effort(requested: str | None) -> str:
    """今回のエフォート。空なら CLI の既定に任せる。

    一覧に無い値は 400 にする。 モデル名と違い、CLI が間違いを教えてくれない ——
    claude は知らない値を黙って捨てて既定で動くので、通してしまうと
    「選んだのに効いていない」ことに誰も気づけない。
    """
    name = (requested or "").strip().lower()
    if not name:
        return ""
    if name not in efforts_now():
        allowed = ", ".join(efforts_now()) or "（この CLI は指定できません）"
        raise HTTPException(400, {"error": f"使えないエフォートです: {name[:40]}", "allowed": allowed})
    return name


def agy_print_timeout(limit: float) -> str:
    """agy の --print-timeout に渡す値(Go の duration 表記)。ブリッジの締め切りの数秒手前。"""
    return f"{max(1, int(limit) - 5)}s"


def resolve_timeout(requested: float | None) -> float:
    """この 1 回の上限秒数。指定が無ければ起動時の既定。

    上限は設けない。 何分かけてよいかを決めるのは呼ぶ側で、ブリッジはそれを
    預かるだけ（暴走を止めるのは呼ぶ側のジョブ管理の仕事）。
    """
    if requested is None:
        return TIMEOUT
    if requested <= 0:
        raise HTTPException(400, {"error": f"上限秒数は正の数にしてください: {requested}"})
    return float(requested)


# codex からシェルの道具を外す指定。**`-s read-only` は「書かせない」であって
# 「読ませない」ではない** —— シェルが残っていると、頼み方ひとつでコンテナ内の
# ファイル(自分の auth.json や /proc/self/environ)を読んで答えに載せられる。
# 会話にも絵にもシェルは要らない(知識は MCP で引き、絵は内蔵の画像ツールが描く)。
# 実測(codex 0.149.0): これを付けると「cat /etc/hostname を実行して」に「できない」と返る。
CODEX_NO_SHELL = ("--disable", "shell_tool", "--disable", "unified_exec")


def build_command(
    out_path: str, prompt: str = "", model: str = "", effort: str = "",
    web: bool = False, max_turns: int | None = None, prompt_path: str = "",
    timeout: float | None = None,
) -> list[str]:
    """CLI の起動コマンドを組む。プロンプトは標準入力から渡す。

    `model` は今回の要求で選ばれたもの。空なら起動時の既定(CHIEZO_BRIDGE_MODEL)、
    それも空なら CLI 自身の既定に任せる。

    引数ではなく標準入力にするのは、Linux の単一引数の長さ上限
    (MAX_ARG_STRLEN = 128KiB)を超えると実行前に E2BIG で落ちるため。
    Chiezo が積む抜粋は簡単にこの桁へ届く。
    """
    model = model or MODEL
    if CLI == "claude":
        cmd = [
            "claude", "-p",
            # 手元の ~/.claude.json 等に入っている別の MCP を拾わせない
            # (コンテナは使い捨てなので普通は無いが、意図しない相手に繋がないための保険)。
            # MCP を繋がない設定でも付ける —— 道具を一切渡さないことを保証するため。
            "--strict-mcp-config",
            # **許した道具以外は聞かずに断らせる**(`dontAsk`)。非対話なので確認を
            # 出されると待ち続けて固まるが、`bypassPermissions` は「全部許す」なので
            # 道具を絞る仕組みとして働かない。
            "--permission-mode", "dontAsk",
            # 組み込みは許すものだけ(BASE_TOOLS の説明のとおり)。MCP の道具は別枠
            "--tools", tools_for(web),
            # **構造化して受け取る。** 素のテキストは最終的な答えしか運ばないので、
            # 使ったトークン数も「エラーとして終わったか」も捨てていた
            # (`_result_of`)。本文は `result` に入る。
            "--output-format", "json",
        ]
        if allowed := allowed_for(web):
            cmd += ["--allowed-tools", allowed]
        if max_turns:
            cmd += ["--max-turns", str(max_turns)]
        if MCP_URL:
            cmd += ["--mcp-config", MCP_CONFIG_PATH]
        if model:
            cmd += ["--model", model]
        if effort:
            cmd += ["--effort", effort]
        return cmd

    if CLI == "antigravity":
        # `-p` はプロンプトを引数で取る(claude/codex のように標準入力からは読まない)。
        # そのため Linux の単一引数の長さ上限(MAX_ARG_STRLEN = 128KiB)に当たりうる ——
        # 超えると実行前に E2BIG で落ちる。
        #
        # 長いときだけファイル経由にする。 短いプロンプトは引数で渡す。長いときは
        # prompt_path へ書き出し、読む先だけを引数で伝えて、CLI にファイルを読ませる。
        # 認証はコンテナ内でサインイン済みである前提(HOME 配下のキャッシュ)。
        if prompt_path:
            cmd = [
                "agy", "-p", LONG_PROMPT_INSTRUCTION.format(path=prompt_path),
                # 読ませるファイルを作業対象に入れる。
                "--add-dir", os.path.dirname(prompt_path),
            ]
        else:
            cmd = ["agy", "-p", prompt]
        # 権限の確認は長さに関わらず外す。 以前は「短いプロンプトは道具も権限も要らない」
        # として付けていなかったが、道具を使うかは長さではなくモデルが決める ——
        # MCP(chiezo)を繋いであり、web で調べる頼み方もするので、短くても道具は要る。
        # print モードには確認の対話が無く、道具が要った瞬間に
        # `invalid arguments: - missing properties 'toolSummary', 'toolAction'` で落ちる
        # (agy 1.1.13 でも 1.1.27 でも同じ。版を上げても直らなかった)。
        # 絵を描く口(ImageRequest)は最初からこれを付けていて、そちらは通っていた。
        #
        # **agy には道具を名指しで許す口が無い**(1.2 系のフラグは
        # `--dangerously-skip-permissions` / `--mode accept-edits|plan` / `--sandbox` だけ)。
        # なので守りは CLI の外で取る —— このコンテナにはサインイン結果のホームしか
        # マウントせず(他の相手の鍵が入った設定 DB は渡さない)、置くネットワークも
        # 取り込みのトリガーへは届かないものにする(compose の chiezo-ai)。
        cmd.append("--dangerously-skip-permissions")
        # agy は print モードに自前の待ち時間を持つ(--print-timeout、既定 5 分)。
        # 渡さないと、ブリッジの上限を伸ばしても 5 分で agy 側が先に諦める。
        # ブリッジの締め切りより数秒手前にして、切れたときは agy 自身の理由が返るようにする
        # (同時に切れるとブリッジが kill してしまい、agy が書いた理由が残らない)。
        cmd += ["--print-timeout", agy_print_timeout(resolve_timeout(timeout))]
        # **手順ごとの出来事を 1 行ずつ受け取る**(`stream-json`。`_spawn_agy` が読みながら
        # 手順と道具を数え、`/health` の `running` とログに出す)。`json` では終わるまで
        # 1 バイトも出ず、10 分を超える回が調べ続けているのか止まっているのかが読めなかった。
        # 最後の `result` の出来事が `json` と同じ形を運ぶので、本文の読み方は変わらない
        cmd += ["--output-format", "stream-json"]
        if model:
            cmd += ["--model", model]
        if effort:
            cmd += ["--effort", effort]
        return cmd

    if CLI == "codex":
        cmd = [
            "codex", "exec",
            # /srv は git リポジトリではないので、既定の拒否を外す
            "--skip-git-repo-check",
            # セッションをディスクに残さない(コンテナは使い捨て)
            "--ephemeral",
            # 生成されたシェルコマンドを実行させない
            "-s", "read-only",
            # シェルの道具そのものを持たせない(CODEX_NO_SHELL)
            *CODEX_NO_SHELL,
            "-c", 'approval_policy="never"',
            # **知識の道具(chiezo)は確認を挟まずに引かせる。**
            # `approval_policy="never"` は「聞かない」であって「許す」ではないので、
            # 確認の要る呼び出しは、対話の無い exec ではそのまま断られる ——
            # 実測(codex 0.154.0):
            #   mcp: chiezo/sources started
            #   mcp: chiezo/sources (failed)
            #   MCP tool call requires approval, but approval policy is never
            # 繋がっているのに 1 件も引けず、相手は「道具なし」と答えて終わった。
            # 繋ぐ先は読み取り専用の口(/mcp/knowledge/)で、生成の道具は出ない。
            # シェルのほうは `-s read-only` のままなので、ここで広がるのは
            # 「Chiezo に問い合わせてよいか」だけ。
            "-c", 'mcp_servers.chiezo.default_tools_approval_mode="auto"',
            # 最後の発言だけをファイルへ。標準出力には進捗も混ざるので、本文はこちらから取る
            "-o", out_path,
            # **進捗を行ごとの JSON で受け取る**(`_result_of`)。素の進捗は
            # 「tokens used / 9,629」と合計しか書かないが、こちらには内訳が載る
            # (実測: input_tokens / cached_input_tokens / output_tokens /
            #  reasoning_output_tokens)。本文はファイルのほうから取るので、
            # この切り替えで答えの取り方は変わらない
            "--json",
        ]
        if model:
            cmd += ["-m", model]
        # 考える量に専用のフラグは無く、設定キーで渡す。 codex は起動時の見出しに
        # `reasoning effort: <値>` と書くので、渡ったことはそこで確かめられる
        # (値そのものは CLI では検証されず、通らない値は API が enum の誤りとして返す)。
        if effort:
            cmd += ["-c", f"model_reasoning_effort={effort}"]
        cmd.append("-")  # プロンプトは標準入力から
        return cmd

    raise RuntimeError(f"未対応の CHIEZO_BRIDGE_CLI: {CLI}")


# CLI が本文と一緒に吐く注意書き。答えに混ざると読み手が困るので落としてログへ回す。
# 許す道具の名前(`--allowed-tools`)が版の変化でずれると出る(綴りは検証される)。
CLI_NOTICE = re.compile(r'^Permission (?:deny|allow) rule ".*?" matches no known tool.*$', re.M)


def strip_cli_notices(text: str) -> str:
    """CLI の注意書きを本文から外す（外した内容はログに残す）。"""
    notices = CLI_NOTICE.findall(text)
    if not notices:
        return text
    log.warning("%s notice: %s", CLI, " / ".join(notices)[:300])
    return CLI_NOTICE.sub("", text).strip()


async def run_cli(
    prompt: str, model: str = "", effort: str = "", web: bool = False,
    max_turns: int | None = None, timeout: float | None = None,
) -> tuple[str, str, dict, str]:
    """CLI を 1 回起動して (本文, CLI が何をしたか, 使ったぶん, 実際に走ったモデル)
    を返す。失敗は HTTPException にする。

    **本文だけでは、相手が何をしたかが誰にも読めない。** 包んでいるのはシェルを
    持ったエージェントで、道具を何回引いたのかも、途中で何に躓いたのかも、
    出るのは CLI の出力のほう —— 絵の口では前から返していた(`/v1/images/generations`)
    のに、会話の口では捨てていたので、**控えの「途中経過」がいつも空だった**。
    """
    if reason := apply_credential():
        raise HTTPException(401, {"error": reason})
    out_path = f"/tmp/chiezo-answer-{uuid.uuid4().hex}.txt"
    # agy で引数に収まらないときだけ、プロンプトをファイルへ出して読ませる(build_command 参照)。
    prompt_path = ""
    if CLI == "antigravity" and len(prompt.encode("utf-8")) >= MAX_ARG_BYTES:
        prompt_path = f"/tmp/chiezo-prompt-{uuid.uuid4().hex}.md"
        try:
            with open(prompt_path, "w", encoding="utf-8") as f:
                f.write(prompt)
        except OSError as e:
            raise HTTPException(500, {"error": f"プロンプトを書き出せませんでした: {e}"}) from e
    try:
        cmd = build_command(out_path, prompt, model, effort, web, max_turns, prompt_path, timeout)
        log.info("running %s (prompt %d bytes%s)", cmd[0], len(prompt.encode("utf-8")),
                 ", via file" if prompt_path else "")
        # agy はプロンプトを引数かファイルで受け取っているので、標準入力には流さない。
        payload = b"" if CLI == "antigravity" else prompt.encode("utf-8")
        async with cli_slot():
            if CLI == "antigravity":
                return await _spawn_agy(cmd, timeout)
            return await _spawn(cmd, payload, out_path, timeout)
    finally:
        # 中身はプロンプトそのものなので、答えを返す前に必ず消す。
        if prompt_path:
            with suppress(OSError):
                os.unlink(prompt_path)


# 失敗の理由として持ち帰る文字数の上限。全部載せると応答もログも読めなくなる。
DETAIL_MAX = 500

# 持ち帰る出力の上限。**全部は運ばない** —— CLI は長い作業ログを吐くことがあり、
# 応答に丸ごと載せると、頼む側の控えも通信も膨らむ。
TRACE_MAX = 20_000
# CLI の出力を載せる鍵。**OpenAI 互換の形の外側に置く**ので、知らない相手は捨てるだけ。
# 絵の口(`/v1/images/generations`)が `trace` で返しているのと同じもの ——
# あちらは互換の形ではないので、素の名前で入れている。
TRACE_KEY = "chiezo_trace"


def _trace(stdout: bytes, stderr: bytes) -> str:
    """CLI が何をしたか。**stdout と stderr の両方**を、出た順ではなく名札つきで返す
    (どちらに出たかで意味が違う相手がいる。`failure_detail` と同じ理由)。"""
    parts = []
    for name, raw in (("stdout", stdout), ("stderr", stderr)):
        text = (raw or b"").decode("utf-8", "replace").strip()
        if text:
            parts.append(f"[{name}]\n{text}")
    return "\n\n".join(parts)[:TRACE_MAX]


def failure_detail(stdout: bytes, stderr: bytes) -> str:
    """CLI が非ゼロで終わったときの理由を組む。

    stderr だけでは足りない。Claude Code は失敗の理由を stdout に書くことがあり
    (実測: `Failed to authenticate. API Error: 401 OAuth access token is invalid.` が
    stdout に出て stderr は空だった)、stderr だけ拾っていた頃は呼ぶ側に
    `claude failed` しか届かなかった —— 認証切れなのか、混んでいるのか、
    上限に当たったのかが後から一切たどれない。

    **言い分を先に拾う。** codex の `--json` は 1 行 1 出来事で、失敗は `turn.failed` /
    `error` の出来事として出る。**web 検索の結果が 1 行で数 KB になる**ので、末尾だけを
    残すと、言い分が検索結果の切れ端に押し出されて消える(実測: 控えに残ったのは
    美術館の目録の URL の途中だけで、なぜ落ちたのかが読めなかった)。

    順は stdout → stderr。**stderr を最後に置く** —— 切り詰めるのは頭のほうなので、
    最後に置いたものが残る。stderr が空の相手(Claude Code は理由を stdout に書く)では
    stdout の末尾が残るので、今までと変わらない。

    **切り詰めるのは頭のほう。** 理由は最後に来る —— CLI の stdout は名乗りと
    受け取ったプロンプトの復唱から始まるので、頭から 500 字取ると
    「OpenAI Codex v0.147.0 / workdir: … / user …」だけが残り、肝心の言い分が
    まるごと落ちる(実測: 絵を保存しなかった理由を調べたのに、控えに残っていたのは
    名乗りと自分が送った依頼文だけだった)。
    """
    out = (stdout or b"").decode("utf-8", "replace").strip()
    err = (stderr or b"").decode("utf-8", "replace").strip()
    said = _failure_events(out)
    parts = [_tail(out, DETAIL_MAX // 2) if said else out, err]
    tail = _tail(" / ".join(p for p in parts if p), DETAIL_MAX)
    # **言い分は切らずに頭に置く**(残りの枠で末尾を添える)
    return f"{said} / {tail}"[: DETAIL_MAX * 2] if said else tail


def _failure_events(stdout: str) -> str:
    """JSONL の出力から、失敗を名乗る出来事の言い分を拾う(無ければ空)。

    **Claude Code の結果(`--output-format json` の 1 行)も拾う。** 失敗は
    `"is_error": true` と `result` の言い分で出るが、そのあとに統計の鍵
    (`subagent_stats` など)が長く続くので、末尾だけを残すと言い分が押し出される
    (本番で `OAuth session expired and could not be refreshed` が控えから消え、
    残ったのは統計の切れ端だけだった)。
    """
    found = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{") or (
            '"error"' not in line and '"is_error"' not in line and "failed" not in line
        ):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("is_error") is True and event.get("result"):
            status = event.get("api_error_status")
            head = f"{event.get('type') or 'result'}" + (f" {status}" if status else "")
            found.append(f"{head}: {str(event['result'])[:300]}")
            continue
        kind = str(event.get("type") or "")
        if kind not in ("turn.failed", "error") and "error" not in event:
            continue
        error = event.get("error")
        message = error.get("message") if isinstance(error, dict) else (error or event.get("message"))
        if message:
            found.append(f"{kind or 'error'}: {str(message)[:300]}")
    return " / ".join(found[-2:])


def _tail(text: str, limit: int) -> str:
    """末尾を残して切り詰める。落としたことが分かるよう頭に印を付ける。"""
    if len(text) <= limit:
        return text
    return "…" + text[-(limit - 1):]


def _tokens(entry, *names: str) -> int:
    """トークン数を 1 つ読む。読めなければ 0(足し算に使うため)。"""
    if not isinstance(entry, dict):
        return 0
    for name in names:
        value = entry.get(name)
        if isinstance(value, int | float):
            return int(value)
    return 0


def _openai_usage(prompt: int, completion: int, cached: int) -> dict:
    """OpenAI 互換の `usage`。**受け手(`app/answer.py`)が読む形に揃える**
    —— こちらで独自の名前を作ると、読む側にも分岐が増える。

    **`prompt_tokens` はキャッシュから読んだぶんを含む**(OpenAI の数え方)。
    `cached_tokens` はその内訳で、外に足すものではない —— 二重に数えると、
    キャッシュが効いているほど使用量が大きく見える。
    """
    if not (prompt or completion):
        return {}
    usage = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }
    if cached:
        usage["prompt_tokens_details"] = {"cached_tokens": cached}
    return usage


def _only_model(entry) -> str:
    """モデルごとの使用量から、実際に走った 1 つを拾う。

    **1 つしか無いときだけ返す。** claude は `modelUsage` にモデルごとの内訳を
    入れてくるが、途中で切り替わった回は 2 つ以上になる —— そこから 1 つを
    選ぶと、**選び方によって署名が変わる**(どれを選んでも嘘になりうる)。
    分からないときは空で返し、頼んだ名前を残す。
    """
    if not isinstance(entry, dict) or len(entry) != 1:
        return ""
    name = next(iter(entry))
    return name if isinstance(name, str) and name.strip() else ""


def _codex_result(raw: str) -> tuple[str, dict, str]:
    """codex の行ごとの JSON(JSONL)から (本文, 使ったぶん) を読む。

    **1 回の依頼が何往復もする**ので、出来事が 1 行ずつ流れてくる。要るのは 2 つだけ:

    - `turn.completed` の `usage` …… その依頼ぜんぶの合計(実測: `input_tokens` /
      `cached_input_tokens` / `cache_write_input_tokens` / `output_tokens` /
      `reasoning_output_tokens`)。**最後のものを採る** —— 途中の行にも載りうる
    - `item.completed` の `agent_message` …… 相手の発言。**本文は普通ファイルから
      取る**(`-o`)ので、ここは書かれなかったときの受け皿

    **`cached_input_tokens` は `input_tokens` の内訳**(実測で 11,520 / 14,610)。
    足すと、キャッシュが効いているほど使用量が大きく見える。

    **読めない行は黙って飛ばす。** 版が変わって知らない出来事が増えても、
    要る 2 つが読めれば足りる。

    **実際に走ったモデルは名乗ってこない**ので空で返す(頼んだ名前が残る)。
    """
    text = ""
    usage: dict = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "turn.completed":
            tokens = event.get("usage")
            usage = _openai_usage(
                _tokens(tokens, "input_tokens"),
                _tokens(tokens, "output_tokens"),
                _tokens(tokens, "cached_input_tokens"),
            )
        elif kind == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                text = str(item.get("text") or "") or text
    return text or raw, usage, ""


def _result_of(raw: str) -> tuple[str, dict, str]:
    """CLI の構造化出力から (本文, 使ったぶん, 実際に走ったモデル) を読む。

    **読めなければ本文だけ返す**(素のテキストとして扱う)。出力の形は CLI の版で
    変わりうるので、読めなくなった日に**全部の呼び出しが落ちる**のでは割に合わない
    —— 落とすのはトークン数だけにして、会話は通す。

    **モデルは名乗ってきたときだけ返す。** こちらが送るのは別名(`opus` など)で、
    どの世代に解決されるかは CLI が決める —— 頼んだ名前だけを控えていると、
    **古い CLI が 1 世代前を選んでいても画面からは分からない**(実際にそうなった)。

    **codex だけ行ごとの JSON**(JSONL)。あちらは 1 回の依頼が何往復もするので、
    出来事が 1 行ずつ流れてくる —— 最後の `turn.completed` に使ったぶんが載る。
    """
    if CLI == "codex":
        return _codex_result(raw)
    if CLI not in ("claude", "antigravity"):
        return raw, {}, ""
    payload = _json_object(raw)
    if payload is None:
        return raw, {}, ""

    if CLI == "claude":
        # **`subtype` は "success" のまま `is_error` が立つ**(実測: 未サインインの回)。
        # 終了コードだけを見ていた頃は、その文面が答えとして保存されていた。
        if payload.get("is_error"):
            detail = str(payload.get("result") or "")[:300]
            raise HTTPException(502, {"error": f"{CLI} failed", "stderr": detail})
        text = str(payload.get("result") or "")
        tokens = payload.get("usage")
        # **Anthropic の `input_tokens` はキャッシュのぶんを含まない**ので、
        # OpenAI の数え方に直すには足す(でないと入力が実際より小さく見える)。
        cached = _tokens(tokens, "cache_read_input_tokens")
        prompt = (_tokens(tokens, "input_tokens") + cached
                  + _tokens(tokens, "cache_creation_input_tokens"))
        return (text or raw,
                _openai_usage(prompt, _tokens(tokens, "output_tokens"), cached),
                _only_model(payload.get("modelUsage")))

    text = str(payload.get("response") or "")
    tokens = payload.get("usage")
    # agy は `total_tokens` を入力 + 出力ちょうどで返す(実測)ので、
    # キャッシュのぶんは入力の内訳として扱う(足さない)。
    return text or raw, _openai_usage(
        _tokens(tokens, "input_tokens"),
        _tokens(tokens, "output_tokens"),
        _tokens(tokens, "cache_read_tokens"),
    ), ""


# ---- agy の手順を読みながら数える ------------------------------------------------
#
# agy の `--output-format stream-json` は 1 行 1 出来事(`init` → `step_update` … → `result`)。
# 手順の出来事は `state`(ACTIVE / DONE)・`step_type`(agent_response / tool …)・
# `tool_name` を持つ。**数えるのは終わった手順と使った道具の名前だけ**で、道具の引数・
# 読んだ中身・答えの途中は残さない(依頼の中身が入る)。

# いま走っている 1 本(`/health` の `running`)。agy は 1 本ずつしか走らないので 1 つで足りる
_RUN: dict | None = None


def _run_summary(run: dict) -> str:
    """手順の数と使った道具(多い順)の一言。"""
    tools = "・".join(f"{name}×{n}" for name, n in run["tools"].most_common(6))
    return f"手順 {run['steps']}" + (f"・道具 {tools}" if tools else "")


def running_now() -> dict | None:
    """いま走っている 1 本の様子(始まった時刻・手順の数・使った道具・最後の動き)。"""
    run = _RUN
    if run is None:
        return None
    now = time.time()
    return {
        "started_at": run["started_at"],
        "seconds": round(now - run["started"]),
        "steps": run["steps"],
        "tools": dict(run["tools"]),
        "last_tool": run["last_tool"],
        "quiet_seconds": round(now - run["last_event"]),
        "summary": _run_summary(run),
    }


def _read_event(run: dict, line: str) -> dict | None:
    """1 行を読んで数える。最後の答え(`result` の中身)ならそれを返す。"""
    try:
        event = json.loads(line)
    except ValueError:
        run["other"].append(line[:PROGRESS_LINE_MAX])
        return None
    if not isinstance(event, dict):
        return None
    run["last_event"] = time.time()
    kind = event.get("event")
    if kind == "result" and isinstance(event.get("result"), dict):
        return event["result"]
    step = event.get("step_update") if kind == "step_update" else None
    if not isinstance(step, dict) or step.get("state") != "DONE":
        return None
    run["steps"] += 1
    if step.get("step_type") == "tool":
        info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
        name = str(step.get("tool_name") or info.get("name") or "?")
        run["tools"][name] += 1
        run["last_tool"] = name
        error = info.get("error") if isinstance(info.get("error"), dict) else None
        log.info(
            "agy step %s: tool %s (%.1fs)%s", step.get("step_index"), name,
            float(step.get("duration_seconds") or 0),
            f" error {error.get('type') or ''!s} {str(error.get('message') or '')[:120]}"
            if error else "",
        )
    return None


async def _spawn_agy(cmd: list[str], timeout: float | None) -> tuple[str, str, dict, str]:
    """agy を 1 回動かし、**手順を読みながら数える**(`_read_event`)。返すものは `_spawn` と同じ。

    `communicate()` で終わりを待っていた頃は、10 分を超える回が web を調べ続けているのか、
    何かを待って止まっているのかが外から読めなかった(上限の 1 時間まで走った回もある)。
    **打ち切るときも、そこまでの手順を理由に添える**。
    """
    global _RUN
    now = time.time()
    run = {
        "started": now,
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "steps": 0, "tools": Counter(), "last_tool": "", "last_event": now, "other": [],
    }
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _RUN = run
    result: dict | None = None
    errors: list[bytes] = []

    async def read_stdout() -> None:
        nonlocal result
        buf = b""
        while chunk := await proc.stdout.read(65536):
            buf += chunk
            *lines, buf = buf.split(b"\n")
            for raw in lines:
                if text := raw.decode("utf-8", "replace").strip():
                    result = _read_event(run, text) or result
        if text := buf.decode("utf-8", "replace").strip():
            result = _read_event(run, text) or result

    async def read_stderr() -> None:
        while chunk := await proc.stderr.read(8192):
            errors.append(chunk)

    limit = resolve_timeout(timeout)
    try:
        await asyncio.wait_for(asyncio.gather(read_stdout(), read_stderr(), proc.wait()), timeout=limit)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise HTTPException(
            504, {"error": f"{CLI} timed out after {limit:.0f}s({_run_summary(run)}・最後の道具 "
                           f"{run['last_tool'] or 'なし'}・最後の動きから "
                           f"{time.time() - run['last_event']:.0f} 秒)"},
        ) from None
    except asyncio.CancelledError:
        log.warning("%s was dropped by the caller; killing it", CLI)
        proc.kill()
        with suppress(Exception):
            await proc.wait()
        raise
    finally:
        if _RUN is run:
            _RUN = None

    log.info("agy finished in %.0fs: %s", time.time() - run["started"], _run_summary(run))
    stderr = b"".join(errors)
    raw = json.dumps(result, ensure_ascii=False) if result is not None else "\n".join(run["other"])
    if proc.returncode != 0 or (result is not None and result.get("status") not in (None, "SUCCESS")):
        said = str((result or {}).get("error") or "")
        detail = failure_detail(raw.encode("utf-8"), stderr)
        detail = f"{said} / {detail}" if said and said not in detail else detail
        log.error("%s exited %s: %s", CLI, proc.returncode, detail)
        raise HTTPException(502, {"error": f"{CLI} failed", "exit_code": proc.returncode, "stderr": detail})
    parsed, usage, ran_as = _result_of(raw)
    text = parsed.strip()
    if not text:
        raise HTTPException(502, {"error": f"{CLI} returned an empty answer"})
    # 途中経過は、手順の数・使った道具と最後の答えの出来事(`_trace` と同じ名札の形)
    trace = _trace(f"{_run_summary(run)}\n{raw}".encode(), stderr)
    return text, trace, usage, ran_as


async def _spawn(
    cmd: list[str], payload: bytes, out_path: str, timeout: float | None
) -> tuple[str, str, dict, str]:
    """組み上げたコマンドを 1 回動かして
    (本文, CLI が何をしたか, 使ったぶん, 実際に走ったモデル) を返す。

    **使ったぶんは読めた相手のぶんだけ**(`_result_of`)。読めなければ空の辞書で、
    受け手は「相手が言わなかった」として扱う —— 0 と書くと、数を返さない相手が
    「0 トークンで動く相手」に見える。
    """
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    limit = resolve_timeout(timeout)
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(payload), timeout=limit
        )
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise HTTPException(504, {"error": f"{CLI} timed out after {limit:.0f}s"}) from None
    except asyncio.CancelledError:
        # **待つのをやめた相手のために走り続けさせない。** 繋ぎが切れると
        # Starlette はこの処理ごと畳むが、子プロセスはそのまま生き残る ——
        # 答えを読む者のいない CLI が、枠と待ち枠を食い続けることになる
        # (chiezo の「止める」はここまで効いて初めて意味を持つ)。
        log.warning("%s was dropped by the caller; killing it", CLI)
        proc.kill()
        with suppress(Exception):
            await proc.wait()
        raise

    if proc.returncode != 0:
        # 中身(プロンプト・応答)はログに出さない。出すのは終了コードと CLI が書いた理由だけ。
        detail = failure_detail(stdout, stderr)
        log.error("%s exited %s: %s", CLI, proc.returncode, detail)
        raise HTTPException(502, {"error": f"{CLI} failed", "exit_code": proc.returncode, "stderr": detail})

    text = ""
    if CLI == "codex":
        try:
            with open(out_path, encoding="utf-8") as f:
                text = f.read().strip()
        except OSError:
            text = ""
        finally:
            # 消せなくても答えは返す(コンテナは使い捨てで、残っても次の起動で消える)。
            with suppress(OSError):
                os.unlink(out_path)
    # **使ったぶんは常に標準出力から読む。** codex は本文をファイルへ逃がしているが、
    # トークン数はそちらに書かれない —— 本文の出どころと分けておく。
    raw = strip_cli_notices(stdout.decode("utf-8", "replace").strip())
    parsed, usage, ran_as = _result_of(raw)
    if not text:
        text = parsed.strip()
    if not text:
        raise HTTPException(502, {"error": f"{CLI} returned an empty answer"})
    return text, _trace(stdout, stderr), usage, ran_as


def _completion(text: str, model: str = "", trace: str = "", usage: dict | None = None) -> dict:
    """OpenAI 互換の応答。**CLI の出力は独自の鍵で添える**(`chiezo_trace`)。

    形の中に混ぜない —— 互換の形を読む相手は知らない鍵を捨てるだけなので足せるが、
    `choices` や `message` の中を勝手に増やすと、そこを厳密に読む相手が壊れる。
    """
    body = {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model or MODEL_LABEL,
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}
        ],
    }
    if trace:
        body[TRACE_KEY] = trace
    # **読めた相手のぶんだけ載せる。** 空の `usage` を載せると、受け手が
    # 「0 トークンで動いた」と読む(言わなかったことと 0 は別)
    if usage:
        body["usage"] = usage
    return body


async def _sse(
    text: str, model: str = "", trace: str = "", usage: dict | None = None
) -> AsyncIterator[str]:
    """SSE で返す。差分は 1 つだけ(CLI を待ち切ってから流すため)。

    受け手(app/answer.py)は差分を順に足すだけなので、粒度は問われない。

    **CLI の出力は締めの塊に載せる**(`TRACE_KEY`)。本文の差分に混ぜると、
    受け手はそれを答えとして足してしまう —— 締めは差分が空なので、拾わない相手は
    そのまま無視できる。
    """
    head = {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model or MODEL_LABEL,
        "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
    }
    yield f"data: {json.dumps(head, ensure_ascii=False)}\n\n"
    tail = dict(head, choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}])
    if trace:
        tail[TRACE_KEY] = trace
    # **使ったぶんも締めに載せる。** 差分のフレームには載せない —— 受け手は
    # 差分を足しながら読むので、途中で数が変わると足し込む先が決まらない
    if usage:
        tail["usage"] = usage
    yield f"data: {json.dumps(tail, ensure_ascii=False)}\n\n"
    yield "data: [DONE]\n\n"


# 認証済みかを CLI に確かめるコマンド。モデルを呼ばないものを選んである ——
# 会話を 1 往復させて確かめると、そのたびにサブスクの枠を食う。
AUTH_CHECK = {
    "claude": ["claude", "auth", "status"],
    "codex": ["codex", "login", "status"],
    "antigravity": ["agy", "models"],
}


async def check_auth() -> tuple[bool, str]:
    """いま実際に認証が通るか。(判定, 理由) を返す。

    認証情報が「登録されているか」ではなく「使えるか」を見る。 打ち間違えたトークンや
    期限切れは、登録の有無では分からない —— 会話して初めて 502 になり、原因を追いにくい。
    """
    if reason := apply_credential():
        return False, reason
    cmd = AUTH_CHECK.get(CLI)
    if not cmd:
        return False, f"未対応の CLI: {CLI}"
    try:
        async with cli_slot(LOCK_WAIT):
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
    except HTTPException:
        # 枠が空かなかっただけ。認証が切れているわけではないので、そう書く。
        return False, "別の呼び出しを実行中のため確認できませんでした"
    except (TimeoutError, OSError) as e:
        return False, f"確認に失敗: {e}"
    if proc.returncode == 0:
        return True, ""
    return False, out.decode("utf-8", "replace").strip()[:300] or "認証されていません"


@app.get("/health")
async def health(check: bool = False) -> dict:
    """立っているかと、認証が通るか。

    `?check=1` を付けると CLI に実際に確かめる(数秒かかる)。付けなければ
    認証情報が置いてあるかを見るだけで即答する —— 管理画面は一覧を描くたびに
    全プロバイダを叩くので、既定は軽いほうにしてある。
    """
    # `build` は動いているイメージのコミット。**版の食い違いを切り分けるため**に出す
    # (ブリッジは LAN に口を開けないので、外から版を確かめる手段がここしかない)。
    body = {
        "status": "ok", "cli": CLI, "model": MODEL_LABEL,
        # **`build` は昔からの形(コミットだけ)を残す** —— 読む側を止めない。
        # 日時は別の鍵で足す(画面はこちらを先に出す)
        "build": BUILD_SHA, "built_at": BUILD_TIME,
    }
    # **いま走っている 1 本と、後ろで待っている数**(CLI は起こさない。軽い)。
    # 1 本ずつしか通さない相手では、前の 1 本が長いと後ろは何も言わずに待つ
    body["running"] = running_now()
    body["waiting"] = _WAITING
    if check:
        ok, reason = await check_auth()
        body["authenticated"] = ok
        if reason:
            body["reason"] = reason
        return body
    # 軽い判定。antigravity は置くものが無いので、ここでは分からない。
    body["authenticated"] = None if CLI == "antigravity" else bool(stored_credential())
    return body


# ---- 使用量(サブスクの枠)-----------------------------------------------------
#
# 枠の数字は CLI の中にしかない。 サブスクで動く相手(ChatGPT / Google AI)の残量を
# 引く口は公開されていないうえ、こちらが控えている認証情報は期限切れになる
# (access_token は短命で、更新するのは CLI)。だから CLI 自身に聞かせる。
#
# モデルは呼ばない。 確かめるたびに枠を食っては本末転倒なので、
# 「認証を確かめる」(`AUTH_CHECK`)と同じ方針にしてある。
#
# claude はここに来ない。 claude CLI には使用量を出すサブコマンドが無く
# **claude も print モードのスラッシュコマンドで取れる**(実測)。
# `claude -p "/usage"` は会話を始めず、CLI 自身の報告が `result` に入って返る ——
# かつては「CLI に出口が無い」として Chiezo が `app.anthropic.com/api/oauth/usage` を
# 直に引いていたが、**あちらは `user:profile` を要求する**ので、預かっている
# `claude setup-token` の長期トークン(推論だけに絞られている)では 403 になっていた。
# CLI に聞けば、CLI が持っている資格情報で通る。
USAGE_CLIS = frozenset({"codex", "antigravity", "claude"})

# Antigravity から使用量を引くコマンド。print モードのスラッシュコマンドで、
# モデルの応答を待たずに CLI 自身が報告を返す(会話も始めず、枠も食わない)。
#
# 聞くのは `/usage`(モデルの枠)であって `/credits` ではない。 あれは有償プランの
# クレジット残高で、無料枠とは別の勘定 —— 実測で「残り 0」でも推論はできていた
# (CLI の changelog にも、空のクレジット応答を残高 0 と読む不具合の記述がある)。
# `CHIEZO_BRIDGE_USAGE_CMD`(カンマ区切り)で外から差し替えられる。
ANTIGRAVITY_USAGE_CMD = [
    e.strip() for e in os.environ.get("CHIEZO_BRIDGE_USAGE_CMD", "").split(",") if e.strip()
] or ["agy", "-p", "/usage", "--output-format", "json"]

# Claude から使用量を引くコマンド。Antigravity と同じ print モードのスラッシュコマンド。
CLAUDE_USAGE_CMD = ["claude", "-p", "/usage", "--output-format", "json"]

USAGE_TIMEOUT = float(os.environ.get("CHIEZO_BRIDGE_USAGE_TIMEOUT", "60") or 60)
# 「何が選べるか」を聞くときの上限。モデルを呼ばないので短くてよい
PROBE_TIMEOUT = float(os.environ.get("CHIEZO_BRIDGE_PROBE_TIMEOUT", "30") or 30)

# claude の報告の 1 行。 実測の形:
#   Current session: 20% used · resets Sep 11, 11pm (Asia/Tokyo)
#   Current week (all models): 80% used · resets Sep 13, 3pm (Asia/Tokyo)
#
# **これは「使った割合」で、Antigravity の「残り」とは逆**。取り違えると、
# 使い切った枠が「まだ全部残っている」ように出る。
# 区切りは中黒(·)だが、版によって変わりうるので**「resets」から後ろ**として読む。
_CLAUDE_USAGE_RE = re.compile(
    r"^(?P<name>[^:]+):\s*(?P<percent>[0-9.]+)%\s*used\b(?:.*?resets\s+(?P<resets>.+?))?\s*$"
)


def _json_object(raw: str) -> dict | None:
    """混ざった出力の中から、JSON の本体(辞書)を 1 つ取り出す。読めなければ None。

    **stderr を stdout に混ぜて読んでいる**(`_run_for_usage`)ので、CLI が
    警告を 1 行吐くだけで `json.loads` が落ちる —— 実測で
    `Warning: no stdin data received in 3s, …` が前に付いた。

    **「最初の `{` から後ろ」では足りない。** 警告のほうに `{` が 1 つでも
    混ざっていると、そこから読み始めて必ず失敗する —— しかも落ち方が
    「JSON が無い」と同じなので、警告が出た日にだけ静かに読めなくなる。
    **`{` を順に試して、最初に読めたものを採る**(`raw_decode` は途中で
    終わっていても、そこまでを 1 つの値として返す)。

    **中身のあるものを採る。** 空の `{}` は警告のほうに混ざりうるが、CLI の本体が
    空であることはない —— 最初に読めたものを無条件に採ると、飾りの `{}` を
    本体として返してしまう(実際にそうなった)。最後まで空しか無ければそれを返す。

    入れ子の `{` は外側が先に読めるので、いちばん大きいものを探す必要は無い。
    """
    decoder = json.JSONDecoder()
    empty: dict | None = None
    at = raw.find("{")
    while at >= 0:
        try:
            value, _ = decoder.raw_decode(raw, at)
        except ValueError:
            at = raw.find("{", at + 1)
            continue
        if isinstance(value, dict):
            if value:
                return value
            empty = empty if empty is not None else value
        at = raw.find("{", at + 1)
    return empty


# claude が言う戻る時刻。**年を書かない**(実測: `Sep 16, 7:10pm (UTC)` /
# `Sep 20, 6am (UTC)`)。分を省く書き方もあるので、時計は 2 通り受ける。
_CLAUDE_RESET_RE = re.compile(
    r"^(?P<date>[A-Za-z]{3}\s+\d{1,2}),\s*(?P<time>\d{1,2}(?::\d{2})?\s*[apAP][mM])"
    r"\s*\((?P<zone>[A-Za-z/]+)\)$"
)


def _claude_reset_at(raw: str) -> str:
    """claude の「戻る時刻」を ISO に直す。読めなければそのまま返す。

    **年が書かれていない**ので、いちばん近い将来として読む —— 年末をまたぐと
    「もう明けている時刻」に見え、画面で戻る先が過去になる。

    **`(UTC)` と書いてあるときだけ直す。** 別の呼び方で来たら手を出さない ——
    読み違えた時刻を出すより、相手の文面をそのまま出すほうがまだ読める。
    """
    text = (raw or "").strip()
    found = _CLAUDE_RESET_RE.match(text)
    if not found or found["zone"].upper() != "UTC":
        return text
    clock = found["time"].replace(" ", "").upper()
    stamp = f"{found['date']} {clock}"
    for shape in ("%b %d %I:%M%p", "%b %d %I%p"):
        try:
            when = datetime.strptime(stamp, shape).replace(tzinfo=UTC)
        except ValueError:
            continue
        now = datetime.now(UTC)
        # 年は書かれていないので 1900 年で解かれる。**近い将来へ寄せる** ——
        # 明ける時刻は普通そこから 1 週間以内にある
        when = when.replace(year=now.year)
        if when < now - timedelta(days=1):
            when = when.replace(year=now.year + 1)
        return when.isoformat(timespec="seconds")
    return text


def _claude_windows(raw: str) -> list[dict]:
    """claude の返事から窓を組む。

    `--output-format json` の `result` に人向けの報告がそのまま入っている。
    **JSON の外側は見ない** —— あそこにあるのはその場の会話のトークン数(全部 0)で、
    サブスクの枠ではない。
    """
    text = raw
    if (payload := _json_object(raw)) is not None:
        text = str(payload.get("result") or "")
    windows = []
    for line in text.splitlines():
        if not (found := _CLAUDE_USAGE_RE.match(line.strip())):
            continue
        name = found["name"].strip()
        windows.append({
            "id": name,
            "label": name,
            # **そのまま使う**(残りへ引き算しない。claude は使った割合を言う)
            "used_percent": round(float(found["percent"]), 1),
            "used": None,
            "limit": None,
            "unit": "",
            "window_minutes": None,
            "resets_at": _claude_reset_at(found["resets"] or ""),
        })
    return windows


def _as_number(value) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _first(entry: dict, *keys):
    """最初に見つかった鍵の値。無い鍵と null は飛ばす。

    `a or b` では書けない —— 使用率 0 や残量 0 は falsy なので、
    値があるのに次の鍵へ流れてしまう(0% の窓が丸ごと消える)。
    """
    for key in keys:
        if entry.get(key) is not None:
            return entry[key]
    return None


def _window_from(name: str, entry: dict, group: str = "") -> dict | None:
    """CLI の返事から窓を 1 つ組む。読めた形だけ拾う。

    相手ごとに名前が違う(`used_percent` で言う相手と、残量そのもので言う相手がいる)ので、
    どちらの形でも読めるようにしてある。読めなければ None を返し、呼び出し側が
    生の返事をそのまま Chiezo へ渡す —— 推測で数字を作らない。

    鍵は snake_case と camelCase の両方を見る。codex は
    `windowDurationMins` / `resetsAt` の形で返すので、片方しか見ないと
    窓の長さと明ける時刻を落とし、名前が `primary` のまま出てしまう。

    `group` は**その窓が属する枠の呼び名**(`_collect` が親から持ってくる)。
    codex は枠を `rateLimitsByLimitId` の下へ束ねて、束のほうに `limitName` を
    書く —— 窓だけ見ていると、どの枠の `primary` なのかが分からない。
    """
    percent = _as_number(_first(entry, "used_percent", "usedPercent"))
    used = _as_number(_first(entry, "used"))
    remaining = _as_number(_first(entry, "remaining"))
    limit = _as_number(_first(entry, "limit", "total"))
    if percent is None and remaining is None and used is None:
        return None
    if limit is None and used is not None and remaining is not None:
        limit = used + remaining
    if percent is None and limit:
        # 残量しか言わない相手のために、使用率はこちらで出す
        percent = round(min(100.0, ((used if used is not None else limit - remaining) / limit) * 100.0), 1)

    resets = _first(entry, "resets_at", "resetsAt", "reset", "resets")
    if resets is None:
        seconds = _as_number(_first(entry, "resets_in_seconds", "resetsInSeconds"))
        if seconds is not None:
            resets = time.time() + seconds
    return {
        "id": str(entry.get("id") or name),
        "label": str(entry.get("label") or entry.get("name") or entry.get("title") or ""),
        "used_percent": percent,
        "used": used,
        "limit": limit,
        "unit": str(entry.get("unit") or ""),
        "window_minutes": _as_number(
            _first(entry, "window_minutes", "windowMinutes", "window_duration_mins", "windowDurationMins")
        ),
        "resets_at": resets,
        # **どの枠のものか**(親が名乗っていれば)。Chiezo が見出しへ添える
        "group": group,
    }


# `agy -p /usage --output-format json` の形(実測 2026-08)。数字は `response` の
# タブ区切りの行にも、`command.data` の構造にも入っている。後者から読む:
#
#   {"command": {"name": "usage", "data": {"groups": [
#       {"name": "Gemini Models", "buckets": [
#           {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
#            "remaining_fraction": 0.986, "reset_time": "2026-08-30T01:45:06Z"}, …]}, …]}}}
#
# 窓は 4 つ(モデルのグループ 2 つ × 週 / 5 時間)。**グループ名は窓の兄弟ではなく親に
# 付いている**ので、入れ子のどこからでも拾う書き方では名前を作れない(同じ
# "Weekly Limit Remaining" が 2 つ並ぶ)—— この形だけは専用に読む。
_WINDOW_LABELS = {"weekly": "直近 7 日", "5h": "直近 5 時間"}

# 窓の長さ(分)。**並べる順を決めるのに要る** —— agy は週を先に返すが、
# 詰まりやすいのは短いほうなので、受け取る側が短い順に並べ替える。
# 見出しは上の表が作るので、ここを足しても画面の文言は変わらない。
_WINDOW_MINUTES = {"weekly": 7 * 24 * 60, "5h": 5 * 60}

# 上の `response` 側。 「グループ  窓の名前  残り%  戻る時刻」のタブ区切り。
# `command.data` の形が変わったときの受け皿として持つ。
_USAGE_LINE_RE = re.compile(
    r"^(?P<group>[^\t]+)\t(?P<name>[^\t]+)\t(?P<percent>[0-9.]+)%\t(?P<resets>\S+)$"
)


def _usage_windows(data: dict) -> list[dict]:
    """`/usage` の構造から窓を組む。読めた窓だけ返す。"""
    windows = []
    for group in data.get("groups") or []:
        if not isinstance(group, dict):
            continue
        group_name = str(group.get("name") or "").strip()
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            fraction = _as_number(bucket.get("remaining_fraction"))
            if fraction is None:
                continue
            # 相手が言うのは「残り」。 画面は使用率で揃えているので、ここで裏返す。
            window = _WINDOW_LABELS.get(str(bucket.get("window") or ""))
            name = window or str(bucket.get("name") or "").strip()
            windows.append({
                "id": str(bucket.get("id") or name),
                "label": f"{group_name}({name})" if group_name and name else (group_name or name),
                "used_percent": round(max(0.0, (1.0 - fraction) * 100.0), 1),
                "used": None,
                "limit": None,
                "unit": "",
                "window_minutes": _WINDOW_MINUTES.get(str(bucket.get("window") or "")),
                "resets_at": bucket.get("reset_time") or None,
                # **枠の呼び名は値としても渡す。** 見出しへ畳むだけでは、Chiezo 側で
                # 「この窓はどのモデルの話か」を判じられない —— agy は Gemini と
                # Claude/GPT で別勘定なので、そこが分かれないと片方の枠切れで
                # 相手ごと避けることになる
                "group": group_name,
            })
    return windows


def _usage_windows_from_text(text: str) -> list[dict]:
    """人向けの行から窓を組む(構造が読めなかったときの受け皿)。"""
    windows = []
    for line in (text or "").splitlines():
        if not (found := _USAGE_LINE_RE.match(line.strip())):
            continue
        remaining = float(found["percent"])
        windows.append({
            "id": f"{found['group']}:{found['name']}",
            "label": f"{found['group']}({found['name']})",
            "used_percent": round(max(0.0, 100.0 - remaining), 1),
            "used": None,
            "limit": None,
            "unit": "",
            "window_minutes": None,
            "resets_at": found["resets"],
            "group": found["group"],
        })
    return windows


def _antigravity_windows(raw: str) -> list[dict]:
    """Antigravity の返事から窓を組む。

    構造(`command.data`)→ 人向けの行 → 入れ子のどこかにある窓、の順に試す。
    どれも読めなければ空を返し、生の返事が理由として画面に出る。
    """
    try:
        payload = json.loads(raw)
    except ValueError:
        return _usage_windows_from_text(raw)
    if not isinstance(payload, dict):
        return []
    data = (payload.get("command") or {}).get("data")
    if isinstance(data, dict) and (windows := _usage_windows(data)):
        return windows
    if windows := _usage_windows_from_text(str(payload.get("response") or "")):
        return windows
    return _windows_in(payload)


def _windows_in(payload, name: str = "") -> list[dict]:
    """入れ子のどこにあっても窓を拾い、同じ窓は 1 つにまとめる。

    返事の外側の形を決め打ちにしない —— CLI の版で 1 段増えるだけで
    「使用量が取れない」に変わってしまうため。中身(窓の形)だけを手掛かりにする。

    そのぶん、同じ窓が 2 つ以上の道筋で見つかることがある。codex は同じ枠を
    `rateLimits` と `rateLimitsByLimitId.<id>` の両方に入れてくるので、
    まとめないと画面に同じ窓が 2 行並ぶ。

    **まとめた後で、名前がぶつかっていないかを見る**(`_unique_ids`)。
    中身の違う別の窓に同じ名前が付いてくることがある(実測: codex は長さの違う
    2 つの窓をどちらも `primary` と名乗る)。名前は推移を束ねる鍵なので、
    ぶつかったままだと**別々の窓が 1 本の線に混ざる** —— 使用率が交互に
    跳ね上がったり 0 に戻ったりして見える。
    """
    return _unique_ids(_dedupe(_collect(payload, name)))


def _collect(payload, name: str = "", group: str = "") -> list[dict]:
    """窓を探して回る本体(まとめる前)。

    **枠の呼び名を親から持って降りる**(`group`)。codex は枠を
    `rateLimitsByLimitId` の下へ束ね、束のほうに `limitName` を書く ——
    窓だけ見ていると、どの枠の `primary` なのかが分からない
    (実測で、同じ `primary` が 2 つ出てくる)。
    """
    found: list[dict] = []
    if isinstance(payload, dict):
        if (window := _window_from(name or "window", payload, group)) is not None:
            return [window]
        here = _group_name(payload) or group
        for key, value in payload.items():
            found += _collect(value, str(key), here)
    elif isinstance(payload, list):
        for i, value in enumerate(payload):
            found += _collect(value, f"{name}{i}" if name else str(i), group)
    return found


def _group_name(payload: dict) -> str:
    """その塊が名乗っている枠の呼び名。**名前があるものだけ拾う** ——
    id(`limitId`)は機械の鍵で、読む人に意味が伝わらない。"""
    for key in ("limitName", "limit_name", "name"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _dedupe(windows: list[dict]) -> list[dict]:
    """中身がそっくり同じ窓を落とす。値が 1 つでも違えば別の窓として残す
    —— 同じ名前でも中身が違うなら、それは別の枠のこと。"""
    seen: set[str] = set()
    unique: list[dict] = []
    for window in windows:
        key = json.dumps(window, sort_keys=True, ensure_ascii=False, default=str)
        if key in seen:
            continue
        seen.add(key)
        unique.append(window)
    return unique


def _unique_ids(windows: list[dict]) -> list[dict]:
    """名前のぶつかった窓を、窓の長さで呼び分ける。

    **ぶつかったものは全部付け替える。** 片方に元の名前を残すと、どちらが残るかが
    相手の並べ方次第になり、**次に聞いたときに入れ替わる** —— 推移を束ねる鍵が
    回ごとに動くと、線がそのたびに繋ぎ変わる。

    長さを持たない窓は見出しで、それも無ければ順番で呼び分ける。順番は最後の
    手段で、相手の並べ方が変わると鍵も変わる —— それでも、混ざったままよりはよい。
    """
    counts: dict[str, int] = {}
    for window in windows:
        counts[window["id"]] = counts.get(window["id"], 0) + 1
    out = []
    for i, window in enumerate(windows):
        if counts.get(window["id"], 0) < 2:
            out.append(window)
            continue
        minutes = window.get("window_minutes")
        if isinstance(minutes, int | float):
            tail = f"{int(minutes)}m"
        else:
            tail = str(window.get("label") or "").strip() or str(i)
        out.append(dict(window, id=f"{window['id']}-{tail}"))
    return out


async def _run_for_usage(cmd: list[str]) -> str:
    """使用量を聞くコマンドを 1 回走らせて、出力をそのまま返す。"""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=USAGE_TIMEOUT)
    except TimeoutError:
        raise HTTPException(504, {"error": f"{USAGE_TIMEOUT:.0f} 秒で応答がありませんでした"}) from None
    except OSError as e:
        raise HTTPException(502, {"error": f"CLI を起動できません: {e}"}) from None
    text = out.decode("utf-8", "replace").strip()
    if proc.returncode != 0:
        raise HTTPException(502, {"error": text[:300] or f"CLI が {proc.returncode} で終了しました"})
    return text


async def _codex_usage() -> tuple[list[dict], str]:
    """Codex の枠。`codex app-server` に `account/rateLimits/read` を投げる。

    JSON-RPC を 1 往復するだけでモデルは呼ばない。`codex exec` を使わないのは、
    あちらは会話を 1 回走らせてしまうため(枠を食う)。
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            "codex", "app-server",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as e:
        raise HTTPException(502, {"error": f"codex app-server を起動できません: {e}"}) from None

    async def _talk() -> tuple[list[dict], str]:
        assert proc.stdin is not None and proc.stdout is not None
        # 初期化してから聞く。 app-server は initialize を受けるまで他の要求に答えない。
        for line in (
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"clientInfo": {"name": "chiezo-bridge", "title": "Chiezo",
                                       "version": "1"}}},
            {"jsonrpc": "2.0", "method": "initialized", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": {}},
        ):
            proc.stdin.write((json.dumps(line) + "\n").encode())
        await proc.stdin.drain()

        # 通知が混ざって流れてくるので、求めた id の応答が来るまで読み飛ばす。
        while raw := await proc.stdout.readline():
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            if message.get("id") != 2:
                continue
            if error := message.get("error"):
                return [], str(error.get("message") or error)[:300]
            result = message.get("result") or {}
            return _windows_in(result), json.dumps(result, ensure_ascii=False)[:RAW_MAX]
        return [], "codex app-server が応答を返しませんでした"

    try:
        return await asyncio.wait_for(_talk(), timeout=USAGE_TIMEOUT)
    except TimeoutError:
        raise HTTPException(
            504, {"error": f"codex app-server が {USAGE_TIMEOUT:.0f} 秒で応答しませんでした"}
        ) from None
    finally:
        with suppress(ProcessLookupError):
            proc.kill()
        with suppress(Exception):
            await proc.wait()


# 最後に取れた枠。**走っている最中に聞かれたときの受け皿**。
#
# 枠を聞くにも CLI を 1 本起こすので、認証情報が回る相手では待ち枠が要り、
# 長い会話の後ろでは取れない(`LOCK_WAIT` で諦める)。そこで**諦める代わりに
# 最後の値を返す** —— 走っている最中こそ枠を見たい場面なのに、そこだけ何も
# 出ないのでは用をなさない。**古い値だと分かる形で返す**(`stale` と `taken_at`)。
_LAST_USAGE: dict | None = None


# 窓を組めなかったときに持ち帰る理由の長さ。**300 では足りなかった** ——
# CLI は人向けの報告を JSON の奥に入れてくるので、頭で切ると metadata だけが残り、
# 「なぜ読めなかったか」が枠の外へ落ちる(実際にそうなった)。
# 外部の相手のエラー(`app/media_backends.py` の `remote_error`)と同じ長さにしてある。
REASON_MAX = 600

# 生の返事をそのまま返す長さの上限。**読めたときにも返す** —— 窓に直せたあとでも
# 「この行は何なのか」を確かめる手が要る(実測: codex が同じ名前の窓を 2 つ返し、
# 片方が何の制限なのか、正規化した後の画面からは分からなかった)。
# **理由より長く取る** —— あちらは読めなかったときの言い訳で、こちらは元の資料
RAW_MAX = 4000


# 会話を始めずに終わった print モードの締め。**枠のパネルではない。**
# 数字はどれも 0 で、見せられても打つ手が分からない(実測の文面をそのまま判定に使う)。
_WRAP_UP_MARKS = ("Total cost:", "Usage:")


def _looks_like_a_wrap_up(text: str) -> bool:
    """枠のパネルではなく、print モードの締めの集計かどうか。

    **語で見る。** 数字で見分けようとすると、本当に使用量が 0 の日と区別できない。
    """
    return all(mark in text for mark in _WRAP_UP_MARKS)


def _usage_reason(raw: str) -> str:
    """窓を組めなかったときに Chiezo へ渡す理由。**人向けの報告のほうを渡す。**

    CLI が返すのは envelope で、読ませたい文面はその中の 1 項目にある
    (claude は `result`、agy は `response`)。envelope をそのまま切り詰めると、
    並び順次第でセッション id やトークン数だけが残る。

    読めなければ元の文字列を返す(codex の JSON-RPC はそれ自体が短い)。
    """
    text = raw
    if (payload := _json_object(raw)) is not None:
        for key in ("result", "response"):
            if isinstance(payload.get(key), str) and payload[key].strip():
                text = payload[key]
                break
    text = text.strip()
    if _looks_like_a_wrap_up(text):
        # **そのまま出しても打つ手が分からない。** 0 が並んだ集計を見せられても、
        # 壊れているのか、そもそも出せない頼み方をしているのかが読めない。
        # **登録の有無で打つ手が違う。** 登録が無いのに締めの集計が返るのは、コンテナの中の
        # サインインが切れたとき(実測: 同じ頃の会話が `OAuth session expired and could
        # not be refreshed` で落ちていた)。そこへ「登録を削除して」と言っても当てはまらない
        if not stored_credential():
            return ("枠のパネルではなく、会話を始めずに終わった締めの集計が返っています。"
                    "認証情報は未登録なので、コンテナの中のサインインが切れています。"
                    "`docker exec -it <ブリッジのコンテナ> claude` で `/login` し直してください"
                    "(このあいだは会話も通りません)。")
        return ("枠のパネルではなく、会話を始めずに終わった締めの集計が返っています。"
                "登録してある `claude setup-token` の長期トークンは推論だけに"
                "絞られていて、枠を出せません。コンテナの中でサインインし"
                "(`docker exec -it <ブリッジのコンテナ> claude` で `/login`)、"
                "管理画面で登録を「削除」してください —— 削除すると無効になるので、"
                "そのあと「接続を試す」→「有効にする」の順に戻します。")
    return text[:REASON_MAX]


async def _read_usage() -> dict:
    """CLI に枠を聞いて、窓の一覧に直す。**待ち枠は取らない**(呼ぶ側の仕事)。"""
    if CLI == "codex":
        windows, raw = await _codex_usage()
    elif CLI == "claude":
        raw = await _run_for_usage(CLAUDE_USAGE_CMD)
        windows = _claude_windows(raw)
    else:
        raw = await _run_for_usage(ANTIGRAVITY_USAGE_CMD)
        windows = _antigravity_windows(raw)
    return {
        "cli": CLI,
        "windows": windows,
        # 窓を組めなかったときだけ意味を持つ(Chiezo がそのまま画面に出す)。
        "reason": "" if windows else _usage_reason(raw),
        # **相手が言ったそのまま。** 窓に直せたときも返す —— 正規化した後の画面には
        # こちらが付けた名前しか出ないので、元を当たれないと「この行は何か」に
        # 答えられない。整形も翻訳もしない(そのまま検索できることに値打ちがある)
        "raw": str(raw or "")[:RAW_MAX],
        "taken_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "stale": False,
    }


@app.get("/usage")
async def usage() -> dict:
    """サブスクの枠(使用量と、いつ戻るか)を CLI に聞く。

    返すのは正規化した窓の一覧と、読めなかったときのための生の返事
    (`reason`)—— 数字にできなくても、CLI が何と言ったかは画面に出せる。

    **走っている最中は最後の値を返す。** 枠を聞くにも CLI を 1 本起こすので、
    認証情報が回る相手では 1 本ずつしか動かせない(`cli_slot`)。断るより、
    **古いと分かる形で値を返す**ほうが役に立つ —— 見たいのは、まさに
    何かを走らせている最中だから。
    """
    global _LAST_USAGE
    if CLI not in USAGE_CLIS:
        raise HTTPException(404, {"error": f"{CLI} は使用量を出せません"})
    if reason := apply_credential():
        raise HTTPException(401, {"error": reason})

    try:
        async with cli_slot(LOCK_WAIT):
            _LAST_USAGE = await _read_usage()
            return _LAST_USAGE
    except HTTPException as e:
        # 待ち枠が取れなかった(= 別の呼び出しが走っている)。控えがあればそれを返す
        if e.status_code != 503 or _LAST_USAGE is None:
            raise
        return {**_LAST_USAGE, "stale": True,
                "reason": "別の呼び出しを実行中のため、最後に取れた値を返しています"}


@app.get("/efforts")
async def efforts() -> dict:
    """**選べる考える量**の一覧。持たない CLI では空を返す。

    OpenAI 互換の口ではないので `/v1` の外に置く(`/usage` と同じ)。
    **ここも CLI を起こさない** —— 起動時に読んだ控えを即答する。
    """
    await _probe_cli()
    return {"efforts": list(efforts_now())}


@app.get("/v1/models")
async def models() -> dict:
    """**選べるモデル**の一覧。選べるものが無い CLI では空を返す。

    かつては、選べるものが無いときに名乗る名前(`MODEL_LABEL`)を 1 つだけ返していた。
    Chiezo の見出しが空にならないようにするためだったが、**同じ口をモデルの選択肢も
    引いている** —— 結果、Antigravity のようにモデルを取らない CLI で
    「Antigravity CLI」がモデルの候補として画面に並び、選べてしまった
    (選ぶと、意味のない名前が相手へ渡り続ける)。

    **ここは「選べるもの」を答える口**なので、無いなら空が正しい。見出しは困らない ——
    応答の `model` に名乗る名前が載っており(`chat_completion`)、Chiezo はそちらを
    実際に走ったモデルとして読む。一覧から名乗れないときは相手の名前へ落ちる
    (`app/views/chat.py`)。
    """
    await _probe_cli()
    return {
        "object": "list",
        "data": [
            {"id": i, "object": "model", "owned_by": "chiezo-bridge"} for i in models_now()
        ],
    }


# ---- 画像生成(CLI の内蔵ツール)---------------------------------------------
#
# サブスクの枠で画像を作るための経路。 API の画像生成(従量課金)とは課金が別で、
# こちらは CLI のログインで動く —— 追加の API キーが要らない。
#
# 持っているのは Codex(image_gen)と Antigravity(imagegen)だけ。 claude は持たない。
# 持たない CLI では 404 を返す。どちらも「エージェントにファイルを書かせる」形なので、
# 段取りは共通で、違うのは起動コマンドだけ。
#
# 書き込みは作業ディレクトリだけに許す。 会話の口は読み取り専用で動かしているが、
# 画像はファイルとして書き出されるので書き込みを許さないと 1 枚も残らない。
# 許すのはこの 1 回のために作った作業ディレクトリだけで、書けた画像を読んだら消す。
# 絵 1 枚の上限。**会話より長く取る** —— 相手はエージェントなので、読んで・
# 道具を使って・描く、をひと通り踏む。実測で成功が 140〜575 秒、
# **元の絵を渡すと倍近く**かかる(参考なし 中央 316 秒 / 参考あり 中央 545 秒)。
IMAGE_TIMEOUT = float(os.environ.get("CHIEZO_BRIDGE_IMAGE_TIMEOUT", "1200") or 1200)

# 生成物として拾う拡張子。どちらの CLI も PNG で保存する(サイズ指定つきでも変わらない)。
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")

# 内蔵の画像ツールを持つ CLI。 ここに無い CLI では 404 を返す。
IMAGE_CLIS = frozenset({"codex", "antigravity"})


class ImageRequest(BaseModel):
    prompt: str
    # OpenAI の画像 API と同じ名前で受ける(呼ぶ側が書き分けなくて済む)。
    size: str = "1024x1024"
    n: int = 1
    model: str | None = None
    # 元にする絵(base64 の PNG)。**使い道が 2 つあり、指示の文面が逆になる**ので
    # `image_mode` で言い分ける:
    #   edit      … これを直す。直す箇所以外は 1 画素も変えない
    #   reference … これを参考に別のものを描く。絵柄・色・線を合わせ、中身は新しく
    # 一から描き直させると絵柄もポーズも毎回振れるので、どちらの用途でも元が要る。
    image: str = ""
    # **参考は複数受ける**(役割が分かれることがある —— 姿勢の見本と絵柄の見本など)。
    # `image` は 1 枚目と同じものが入る(頼む側が古いときの逃げ道)。
    # **直すほう(edit)は 1 枚だけ** —— 何枚も同時に直すという指示が成立しない。
    images: list[str] = []
    image_mode: str = "edit"


# 元の絵を置くファイル名。 エージェントに名指しで伝えるので、決め打ちにする。
SOURCE_NAME = "source.png"


def source_name(index: int) -> str:
    """複数渡されたときのファイル名。**1 枚のときは今までと同じ名前**にする ——
    `source-1.png` に変えると、エージェントに名指しで伝えている文面も変わる。
    """
    return SOURCE_NAME if index == 0 else f"source-{index + 1}.png"

# 元の絵の使い道。 **文面が逆になる**ので、渡す側が言い分ける ——
# 直すのに「参考に」と言うと別の絵を描き、参考にしたいのに「直せ」と言うと
# 元の絵がそのまま返ってくる。既定(`image_mode`)は直す側の "edit"。
MODE_REFERENCE = "reference"


# 元の絵の渡し方を名指しする一文(Codex のみ)。 内蔵ツールには入力画像の口が 2 つ
# (会話に添付された絵 / referenced_image_paths のファイル)ある。
#
# **添付(`codex exec -i`)のほうを使わせる。** ファイルの口は codex 自前の
# サンドボックス(bubblewrap)越しに読むので、非特権のユーザー名前空間を作れない
# ホストでは `fs sandbox helper failed: bwrap: No permissions to create a new namespace`
# で落ちる。以前はそれを避けるためにサンドボックスごと外していた(danger-full-access)が、
# 添付なら CLI 自身が起動時に読むので、サンドボックスを緩めなくて済む。
# 名指ししないと、添付が無いと思ってファイルの口を選ぶことがある。
SOURCE_HINT = (
    " The same image file(s) are attached to this conversation in the same order: "
    "pass those attached conversation images to the image tool; "
    "do not use referenced_image_paths."
)


# 保存のしかたを言い添える一文(Codex のみ)。シェルの道具を外してあるので、内蔵の
# 画像ツールが置いた先($CODEX_HOME/generated_images)から作業ディレクトリへ写そうとして
# 失敗を重ねる(実測: `patch rejected: empty patch` を挟んで 1 往復ぶん遠回りした)。
# 置いた先はこちらが拾う(`_collect_images` の共有の保存先)ので、写させない。
SAVE_NOTE = (
    " If the image tool saves the file somewhere else by itself, that is fine:"
    " do not try to copy, move or rewrite it."
)


def _image_prompt(body: ImageRequest, out_dir: str) -> str:
    """Codex に渡す指示。保存先と枚数を言い切る —— 相手はエージェントなので、
    曖昧だと説明だけ返してファイルを書かないことがある。

    元の絵があるときは**編集の指示に切り替える**。「描いて」と言うと、置いてある絵を
    参考にしただけの別の絵を描いてしまう —— 直す箇所以外は 1 画素も変えるな、と
    言い切るのが要点。
    """
    encoded = body.images or ([body.image] if body.image else [])
    hint = SOURCE_HINT if encoded and CLI == "codex" else ""
    save = SAVE_NOTE if CLI == "codex" else ""
    if encoded and body.image_mode == MODE_REFERENCE:
        # **渡した順にファイルを名指しする。** 役割(姿勢の見本・絵柄の見本…)は
        # こちらでは決めない —— 依頼文の中で「1 枚目は…」と書けるように、
        # 順番とファイル名の対応だけを伝える
        listed = ", ".join(f"{out_dir}/{source_name(i)}" for i in range(len(encoded)))
        plural = "images" if len(encoded) > 1 else "image"
        order = (" They are listed in the order the request refers to them "
                 "(the 1st, the 2nd, and so on)." if len(encoded) > 1 else "")
        return (
            f"Look at the existing {plural} {listed} and use them as "
            f"references.{order}{hint}\n\n"
            f"{body.prompt}\n\n"
            "Draw a NEW picture. Match the reference's drawing style exactly — the same "
            "line weight and outline colour, the same flat colouring, the same "
            "proportions and head-to-body ratio, the same level of detail and the same "
            "framing and size. Do not copy its subject or its pose; draw what the "
            "description above asks for. "
            f"Save the new image as PNG into {out_dir}/ (use names like out-1.png), "
            "leaving the reference file untouched. "
            "Do not create any other files, do not write code, and do not explain. "
            "When the file is saved, reply with just the file path." + save
        )
    if encoded:
        return (
            f"Edit the existing image {out_dir}/{SOURCE_NAME}.{hint}\n\n"
            f"{body.prompt}\n\n"
            "This is an edit, not a new drawing. Keep every other part of the picture "
            "exactly as it is — same character, same colours, same line work, same "
            "composition, same size. Do not redraw the parts you were not asked to "
            f"change. Save the edited image as PNG into {out_dir}/ (use names like "
            "out-1.png), leaving the original file untouched. "
            "Do not create any other files, do not write code, and do not explain. "
            "When the file is saved, reply with just the file path." + save
        )
    return (
        f"Generate {body.n} image(s) at {body.size} for this description:\n\n"
        f"{body.prompt}\n\n"
        f"Save the result as PNG into {out_dir}/ (use names like out-1.png). "
        "Do not create any other files, do not write code, and do not explain. "
        "When the file is saved, reply with just the file path." + save
    )


def image_command(out_dir: str, model: str = "", sources: list[str] | tuple[str, ...] = ()) -> list[str]:
    """Codex に絵を描かせる起動コマンド。プロンプトは標準入力から渡す。

    **書けるのは作業ディレクトリだけ**(`-s workspace-write` + `-C`)で、シェルの道具は
    持たせない(CODEX_NO_SHELL)。描くのも保存するのも内蔵の画像ツールが直に行う。

    **元の絵は添付で渡す(`-i`)。** 以前は `danger-full-access` でサンドボックスごと
    外していた —— codex は許可されたファイルの読みを bubblewrap 越しに行い、
    非特権のユーザー名前空間を作れないホストでは `unable to read referenced image at
    …/source.png: fs sandbox helper failed: bwrap: No permissions to create a new
    namespace` で落ちるため(書き出しは通るので、編集だけが「画像を保存しませんでした」
    に見えていた)。添付は CLI 自身が起動時に読むので、この補助プロセスを通らない。
    """
    cmd = ["codex", "exec"]
    # `-i` は値を複数取るので、直後に別のフラグを置いて区切る(最後の `-` を
    # 絵のパスとして食われないように、先頭側に並べる)
    for path in sources:
        cmd += ["-i", path]
    cmd += [
        # /srv は git リポジトリではないので、既定の拒否を外す
        "--skip-git-repo-check",
        # セッションをディスクに残さない(コンテナは使い捨て)
        "--ephemeral",
        "-s", "workspace-write",
        *CODEX_NO_SHELL,
        "-c", 'approval_policy="never"',
        "-C", out_dir,
    ]
    if model:
        cmd += ["-m", model]
    cmd.append("-")  # プロンプトは標準入力から
    return cmd


def _shared_root() -> str:
    """内蔵ツールの既定の保存先。使い回されるので中身は前回のものが残る。

    これは Codex の話。Antigravity は頼んだ場所へ直接書くので、
    こちらを見るのは「作業ディレクトリに何も無かったとき」の保険にしかならない。
    """
    return os.path.join(_codex_home(), "generated_images")


def _existing(root: str) -> frozenset[str]:
    """走らせる前に共有の保存先にあったもの。あとで除くために覚えておく。"""
    return frozenset(
        os.path.join(dirpath, name)
        for dirpath, _dirs, files in os.walk(root)
        for name in files
    )


def _write_source(body: ImageRequest, out_dir: str) -> list[str]:
    """直す元の絵を作業ディレクトリへ置く。置かなければ空文字。

    **エージェントに見せられるのはこの作業ディレクトリだけ**(`-s workspace-write` /
    `--dangerously-skip-permissions` で許してあるのがここ)。頼む側のディスクは
    見えないので、絵そのものを base64 で受け取ってこちらで書く。
    codex にはここに置いたファイルを添付(`-i`)としても渡す(`image_command`)。
    """
    encoded = body.images or ([body.image] if body.image else [])
    if not encoded:
        return []
    paths = []
    for i, item in enumerate(encoded):
        try:
            data = base64.b64decode(item, validate=True)
        except (ValueError, binascii.Error) as e:
            raise HTTPException(400, {"error": "image は base64 で渡してください"}) from e
        path = os.path.join(out_dir, source_name(i))
        with open(path, "wb") as f:
            f.write(data)
        paths.append(path)
    return paths


def _collect_images(
    out_dir: str, since: float, seen: frozenset[str] = frozenset(),
    skip: tuple[str, ...] | list[str] = ()
) -> list[bytes]:
    """この実行で増えた画像を拾う。

    作業ディレクトリを先に見る。 そこは 1 回ごとに作り直すので取り違えようがない。
    内蔵ツールが既定の保存先へ置いた場合だけ、そちらを見る —— あちらは使い回される
    ので、走らせる前にあったもの(`seen`)を除く。mtime だけで選ぶと、
    同時に走った別の実行の絵まで拾ってしまう。

    **置いた元の絵(`skip`)は拾わない。** こちらが今書いたものなので mtime も新しく、
    除かないと「直っていない絵」を成果として返してしまう。
    """
    def scan(root: str, skip: frozenset[str]) -> list[tuple[float, str]]:
        found: list[tuple[float, str]] = []
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                if not name.lower().endswith(IMAGE_SUFFIXES):
                    continue
                path = os.path.join(dirpath, name)
                if path in skip:
                    continue
                try:
                    stat = os.stat(path)
                except OSError:
                    continue
                # 「この実行で出来たもの」だけ。前回の生成物を混ぜない
                if stat.st_mtime >= since - 1:
                    found.append((stat.st_mtime, path))
        return found

    skipped = frozenset(skip)
    found = scan(out_dir, skipped) or scan(_shared_root(), seen)

    out = []
    for _when, path in sorted(found):
        try:
            out.append(Path(path).read_bytes())
        except OSError:
            continue
    return out


@app.post("/v1/images/generations")
async def images_generations(body: ImageRequest):
    """画像を作って base64 で返す(OpenAI の画像 API と同じ形)。"""
    if CLI not in IMAGE_CLIS:
        raise HTTPException(
            404,
            {
                "error": f"{CLI} は画像生成を持っていません",
                "hint": "画像を作れるのは Codex と Antigravity の内蔵ツールだけです"
                f"(CHIEZO_BRIDGE_CLI={' / '.join(sorted(IMAGE_CLIS))} のブリッジへ投げてください)",
            },
        )
    if not body.prompt.strip():
        raise HTTPException(400, {"error": "prompt must not be empty"})
    # 会話の口と同じ検査を、枠を待つ前に掛ける。`-` で始まる名前は CLI の引数として
    # 渡ると、フラグとして読まれる(`--dangerously-…` を外から注ぎ込まれかねない)
    resolve_model(body.model)
    if reason := apply_credential():
        raise HTTPException(401, {"error": reason})

    # 1 枚 1 分以上かかる相手なので、枠が空くまで待つ(会話と同じ扱い)。
    async with cli_slot():
        return await _generate_images(body)


# 進捗としてログへ流す 1 行の長さ。溢れた出力でログを埋めないための歯止め。
PROGRESS_LINE_MAX = 300


async def _pump(stream: asyncio.StreamReader, name: str, sink: list[bytes]) -> None:
    """CLI の出力を読みながらログへ流し、同時に溜める。

    **`communicate()` では、固まったときに何も残らない。** あれは相手が終わるまで
    1 バイトも渡してくれないので、上限で打ち切って kill すると、そこまでの出力ごと
    消える —— 実測で、20 分待って 504 になった回のログは「開始」と「504」の 2 行
    だけで、相手が何をしていたのか(描いていたのか、確認を待っていたのか、
    そもそも動いていなかったのか)を後から一切たどれなかった。

    読みながら流せば、**止まっている最中でも `docker logs` で追える**。

    `readline()` は使わない。 長い行(base64 を吐く相手がいる)で
    `ValueError: Separator is not found, and chunk exceed the limit` になり、
    出力を取りこぼす。塊で読んで、こちらで行に割る。
    """
    buf = b""
    while chunk := await stream.read(8192):
        sink.append(chunk)
        buf += chunk
        *lines, buf = buf.split(b"\n")
        for raw in lines:
            if text := raw.decode("utf-8", "replace").strip():
                log.info("%s image %s| %s", CLI, name, _tail(text, PROGRESS_LINE_MAX))
        # 改行を打たない相手で溜め込まない(溜めるのは sink の役目)
        if len(buf) > PROGRESS_LINE_MAX * 4:
            buf = buf[-PROGRESS_LINE_MAX:]
    if text := buf.decode("utf-8", "replace").strip():
        log.info("%s image %s| %s", CLI, name, _tail(text, PROGRESS_LINE_MAX))


async def _feed(proc: asyncio.subprocess.Process, payload: bytes) -> None:
    """標準入力へ渡して閉じる。**読まずに終える相手で落とさない**
    (codex はプロンプトを標準入力から取るが、先に諦めると受け口が閉じている)。

    読み出しと同時に走らせる。 先に書き切ろうとすると、相手が出力を吐き続けた
    ときにパイプが詰まって、こちらも相手も進まなくなる。
    """
    try:
        if payload:
            proc.stdin.write(payload)
            await proc.stdin.drain()
        proc.stdin.close()
    except (BrokenPipeError, ConnectionResetError):
        pass


async def _generate_images(body: ImageRequest) -> dict:
    started = time.time()
    seen = _existing(_shared_root())
    model = resolve_model(body.model)
    with tempfile.TemporaryDirectory(prefix="chiezo-image-") as out_dir:
        sources = _write_source(body, out_dir)
        prompt = _image_prompt(body, out_dir)
        if CLI == "antigravity":
            # agy はプロンプトを引数で取る(会話の口と同じ)。作業ディレクトリは
            # cwd で渡し、確認は出させない(非対話なので待ちに入ると固まる)。
            cmd = ["agy", "-p", prompt, "--dangerously-skip-permissions",
                   # 会話の口と同じく、agy 自前の 5 分の待ち時間をこちらの上限に合わせる。
                   "--print-timeout", agy_print_timeout(IMAGE_TIMEOUT)]
            if model:
                cmd += ["--model", model]
            payload = b""
        else:
            cmd = image_command(out_dir, model, sources)
            payload = prompt.encode("utf-8")

        # **モデルもログに出す。** 指定しなければ CLI の既定(＝一番重いもの)で走るので、
        # 遅かったときに「何で走っていたのか」が分からないと切り分けられない。
        log.info("running %s image tool (prompt %d bytes, model=%s)", CLI,
                 len(prompt.encode("utf-8")), model or "(CLI の既定)")
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=out_dir,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_chunks: list[bytes] = []
        err_chunks: list[bytes] = []

        async def _run() -> None:
            await asyncio.gather(
                _feed(proc, payload),
                _pump(proc.stdout, "out", out_chunks),
                _pump(proc.stderr, "err", err_chunks),
            )
            await proc.wait()

        try:
            await asyncio.wait_for(_run(), timeout=IMAGE_TIMEOUT)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            # **打ち切るときこそ、言い分を残す。** ここを捨てていたせいで、
            # 固まる相手の原因究明が一歩も進まなかった
            said = failure_detail(b"".join(out_chunks), b"".join(err_chunks))
            log.error("%s image tool timed out after %.0fs: %s",
                      CLI, IMAGE_TIMEOUT, said or "(何も言わなかった)")
            raise HTTPException(504, {
                "error": f"{CLI} が {IMAGE_TIMEOUT:.0f}s で終わりませんでした",
                "said": said or "(何も言わなかった)",
            }) from None

        stdout, stderr = b"".join(out_chunks), b"".join(err_chunks)

        if proc.returncode != 0:
            detail = failure_detail(stdout, stderr)
            log.error("%s image tool exited %s: %s", CLI, proc.returncode, detail)
            raise HTTPException(502, {"error": f"{CLI} failed", "exit_code": proc.returncode,
                                      "stderr": detail})

        images = _collect_images(out_dir, started, seen, skip=sources)

    if not images:
        # 説明だけ返してファイルを書かないことがある(相手はエージェント)。
        # **そのとき何と言ったかを必ず添える。** 添えないと、断られたのか・
        # 保存先を間違えたのか・そもそも描けなかったのかが呼ぶ側から一切たどれない
        # (実際、絵の編集が 2 回続けて失敗したときに理由が分からず足止めになった)。
        # 終了コードは 0 なので `failure_detail` の経路には来ない
        said = failure_detail(stdout, stderr)
        log.error("%s image tool wrote no image: %s", CLI, said or "(何も言わなかった)")
        raise HTTPException(502, {
            "error": f"{CLI} が画像を保存しませんでした",
            "said": said or "(何も言わなかった)",
        })

    return {
        "created": int(started),
        "data": [{"b64_json": base64.b64encode(data).decode()} for data in images[: body.n]],
        # **成功したときも CLI の出力を返す。** 相手はシェルを持っているので、
        # 何をしたのかはここにしか出ない。前は失敗したときしか拾っていなかったので、
        # うまくいった回に何をしていたのかが誰にも読めなかった
        "trace": _trace(stdout, stderr),
    }


@app.post("/v1/chat/completions")
async def chat_completions(body: ChatRequest):
    if not body.messages:
        raise HTTPException(400, {"error": "messages must not be empty"})
    # **畳んだ名前も、モデル + 考える量の 2 つ組も受ける。** 画面は畳んだほうへ
    # 移ったが、**前から保存されている設定は 2 つ組のまま** —— 片方しか受けないと、
    # 指定した覚えのあるものが指定なしで走り出す(画面には何も出ない)。
    # **名前に埋まっているほうが勝つ** —— そちらのほうが具体的で、選び直した結果である
    model, folded = split_model(resolve_model(body.model))
    effort = folded or resolve_effort(body.reasoning_effort)
    text, trace, usage, ran_as = await run_cli(
        build_prompt(body.messages), model, effort, body.chiezo_web,
        body.chiezo_max_turns, body.chiezo_timeout,
    )
    # **名乗ってきたらそちらを返す。** こちらが送るのは別名(`opus` など)で、
    # どの世代に解決されるかは CLI が決める —— 頼んだ名前を返していると、
    # 古い CLI が 1 世代前を選んでいても頼んだ側からは分からない
    model = ran_as or model
    if body.stream:
        return StreamingResponse(
            _sse(text, model, trace, usage),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    return JSONResponse(_completion(text, model, trace, usage))
