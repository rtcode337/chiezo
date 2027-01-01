"""compose ファイル同士の食い違いを見張るテスト。

Chiezo の compose は「本体 + 上書き」に分けてあり、上書き側は重ねるだけなので
構造上ずれない。ずれるのは単体定義(docker-compose.standalone.example.yml)だけで、
これは `${...}` も profile も使えない環境向けに値を直書きしたコピーだから、
本体を変えたときに手で追従させるしかない。実際に 2 回取り残された
(web 検索の設定一式と、回答パイプラインの調整)。

そこで「本体の chiezo-app に渡している環境変数が、単体定義にも(コメントとしてでも)
出てきているか」を照合する。コメントでよいことにしてあるのは、単体定義では
任意の設定をコメントアウトで並べておくのが作法だから。

docker や PyYAML の外部コマンドには依存しない(YAML として読むのは本体だけで、
単体定義は文字列として走査する)。
"""
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "docker-compose.yml"
STANDALONE = ROOT / "docker-compose.standalone.example.yml"
ANSWER = ROOT / "docker-compose.llm.yml"

# 単体定義にはあえて載せていないもの。ここに足すときは「なぜ単体定義に要らないか」を書くこと。
STANDALONE_EXEMPT = {
    # イメージのタグは単体定義では直書きする(${...} が解決できないため)
    "CHIEZO_APP_IMAGE",
    "CHIEZO_INGEST_IMAGE",
}

# 「答える」層の上書き(docker-compose.llm.yml)が持つコンテナ。推論サーバだけ ——
# 検索エンジン(SearXNG)は本体側にある(web 検索と推論は独立していて、chiezo が agent
# ループを回す相手なら検索は要るのに、以前は検索のために推論サーバまで立ち上がっていた)。
ANSWER_CONTAINERS = {"chiezo-llm"}

# 単体定義には載せないコンテナ。 推論サーバはモデルの置き場(数 GB)と GPU の設定が
# 環境ごとに違い、別サーバーのものを指せば済むため。
# (SearXNG は素のイメージ + configs で設定を流し込むので、単体定義にも載せてある)
STANDALONE_EXCLUDED_CONTAINERS = {"chiezo-llm"}

# リポジトリが持たない compose は見ない。 単体定義に実値を書いた
# docker-compose.standalone.yml は .gitignore 済みで、置くかどうかも中身も
# 環境ごとに違う（ホストの絶対パスが入る）。手元にそれがある環境でだけテストが
# 落ちるのは、見張りたいものと関係がない。
LOCAL_ONLY = {"docker-compose.standalone.yml"}


def _compose_files() -> list[Path]:
    """リポジトリが持っている compose ファイル。"""
    return sorted(p for p in ROOT.glob("docker-compose*.yml") if p.name not in LOCAL_ONLY)


def _service_env_keys(compose_path: Path, service: str) -> set[str]:
    """compose の 1 サービスに渡している CHIEZO_* の環境変数名を集める。"""
    doc = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    env = doc["services"][service].get("environment") or []
    # 本体は list 形式(KEY=値)、単体定義は dict 形式。どちらでも名前だけ取る。
    names = env.keys() if isinstance(env, dict) else (item.split("=", 1)[0] for item in env)
    return {n for n in names if n.startswith("CHIEZO_")}


def test_standalone_covers_base_env():
    """本体が chiezo-app に渡す設定は、単体定義にも出てくること。"""
    base = _service_env_keys(BASE, "chiezo-app") - STANDALONE_EXEMPT
    text = STANDALONE.read_text(encoding="utf-8")
    missing = sorted(k for k in base if k not in text)
    assert not missing, (
        "docker-compose.yml にあって単体定義に無い設定: "
        f"{missing}。docker-compose.standalone.example.yml に追従させること"
        "(使わないなら STANDALONE_EXEMPT に理由付きで足す)"
    )


def test_nothing_is_meant_to_be_published():
    """**外に出す面を持たないこと。** Chiezo は安全なネットワークの中からしか触らせない。

    かつては、やること層だけを Google のログイン付きで外へ出す `chiezo-tasks` が
    いた。あの面を畳んだので、認証を持つサービスも、それ専用のポートも残っていない
    —— 残しておくと「外に出してもよい口がある」と読めてしまう。
    """
    for path in (BASE, STANDALONE):
        text = path.read_text(encoding="utf-8")
        for token in ("chiezo-tasks", "GOOGLE_CLIENT_ID", "ALLOWED_EMAIL", "7015"):
            assert token not in text, f"{path.name} に外へ出す面の名残がある: {token}"


def test_standalone_has_no_answer_containers():
    """単体定義は推論サーバ・検索エンジンを持たないこと(設定だけを載せる)。"""
    doc = yaml.safe_load(STANDALONE.read_text(encoding="utf-8"))
    assert not (set(doc["services"]) & STANDALONE_EXCLUDED_CONTAINERS), (
        "推論サーバ・検索エンジンのコンテナが単体定義に入っている。"
        "別サーバーのものを指すか、リポジトリを置ける環境で docker-compose.yml を使うこと"
    )


def test_websearch_container_is_in_the_base():
    """SearXNG は本体側にあること(推論サーバと同居させない)。

    web 検索と推論は独立している —— ローカルの推論サーバでも Gemini でも、chiezo が
    agent ループを回す相手なら検索は要るのに、「答える」層の上書きに置いていた頃は、
    検索を使いたいだけで数 GB の推論サーバまで立ち上げることになっていた。
    """
    base = yaml.safe_load(BASE.read_text(encoding="utf-8"))
    assert "searxng" in base["services"]
    # profile を付けない(本体を上げれば一緒に立つ)
    assert not base["services"]["searxng"].get("profiles")


@pytest.mark.parametrize("path", [BASE, STANDALONE])
def test_the_websearch_volumes_are_named(path: Path):
    """イメージが VOLUME 宣言しているパスには名前付きボリュームを当てること。

    名前を付けないと、コンテナを作り直すたびに名前の無いボリュームが作られ、古いものが
    誰にも使われずに溜まり続ける(実際に作り直しの回数ぶん増えていた)。
    """
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    mounts = {str(m).split(":")[1]: str(m).split(":")[0] for m in doc["services"]["searxng"].get("volumes") or []}
    for target in ("/etc/searxng", "/var/cache/searxng"):
        assert target in mounts, f"{target} に名前付きボリュームが無い"
        assert mounts[target] in doc["volumes"]


@pytest.mark.parametrize("path", [BASE, STANDALONE])
def test_the_websearch_settings_ride_on_configs(path: Path):
    """設定は configs で流し込むこと(独自イメージもマウントも作らない)。

    上流のイメージは `/etc/searxng` を VOLUME 宣言しているので、**設定を焼き込んでも
    匿名ボリュームに隠れる** —— 実際に空の settings.yml に隠されて起動しなくなっていた。
    ホストのファイルを重ねる形も、リポジトリを置けない環境(単体定義)では使えない。
    configs はボリュームより深いパスへ置かれるので、どちらの問題も起きない。
    """
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    searxng = doc["services"]["searxng"]
    # ホストのファイルを重ねない(名前付きボリュームは可。下のテスト参照)
    for mount in searxng.get("volumes") or []:
        assert not str(mount).startswith((".", "/", "~")), f"設定をホストのマウントで渡さないこと: {mount}"
    assert "chiezo-searxng" not in searxng["image"], "独自イメージを作らないこと"
    targets = [c["target"] for c in searxng["configs"]]
    assert "/etc/searxng/settings.yml" in targets
    content = doc["configs"]["chiezo-searxng-settings"]["content"]
    settings = yaml.safe_load(content)
    # 既定を土台にすること。継承を切ると default_doi_resolver 等が消えて起動に失敗する
    # (`true` でも、engines を間引く書き方でも継承は効く)
    inherit = settings.get("use_default_settings")
    assert inherit, "既定の継承を切らないこと"
    # **使えない相手は外しておく。** 残すと起動のたびに登録に失敗して ERROR が並び、
    # 本当に見たい行がそこに埋もれる —— wikidata は公開の SPARQL に 403 で断られ
    # (こちらは Wikipedia も Wikidata も手元に持っている)、ahmia / torch は
    # Tor を立てていないので必ず失敗する
    removed = (inherit if isinstance(inherit, dict) else {}).get("engines") or {}
    assert set(removed.get("remove") or []) >= {"wikidata", "ahmia", "torch"}
    # Chiezo は format=json で引く。既定は html だけなので、この行が無いと検索が壊れる
    assert "formats: [html, json]" in content


def test_answer_overlay_defines_only_containers():
    """「答える」層の上書きが持つのはコンテナだけで、chiezo-app の設定は本体側にあること。

    推論を LAN の別マシンに任せる使い方では、コンテナは要らず設定だけが要る。
    設定をこちらへ移すと、その使い方でこのファイルを重ねる羽目になる。
    """
    doc = yaml.safe_load(ANSWER.read_text(encoding="utf-8"))
    assert set(doc["services"]) == ANSWER_CONTAINERS
    assert "CHIEZO_LLM_URL" in _service_env_keys(BASE, "chiezo-app"), (
        "「答える」層の機能フラグ(CHIEZO_LLM_URL)は本体側に置くこと"
    )


@pytest.mark.parametrize("path", _compose_files())
def test_compose_files_parse(path: Path):
    """どの compose ファイルも YAML として読めること(貼り付けミスの検知)。"""
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert "services" in doc, f"{path.name} に services が無い"


def test_overrides_do_not_duplicate_base():
    """上書きファイルが本体の設定を写していないこと。

    以前 docker-compose.build.yml が本体の完全なコピーで、そのぶん取り残された。
    上書きは「本体との違い」だけを書く —— 行数で機械的に見張る。
    """
    overrides = [
        p for p in _compose_files()
        if p.name not in {"docker-compose.yml", "docker-compose.standalone.example.yml",
                          "docker-compose.llm.yml"}
    ]
    base_lines = len(BASE.read_text(encoding="utf-8").splitlines())
    for path in overrides:
        body = [
            ln for ln in path.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        assert len(body) < base_lines // 2, (
            f"{path.name} が本体を写している疑い(実質 {len(body)} 行)。"
            "上書きには本体との違いだけを書くこと"
        )


def test_the_app_does_not_depend_on_the_trigger():
    """読むだけの使い方で chiezo-trigger を立てずに済むこと。

    depends_on に書くと、取り込みを一切しない構成でも一緒に立ち上げることになる。
    居ないときは管理画面がそのぶんのボタンを押せなくする(app/views/admin.py)。
    """
    doc = yaml.safe_load(BASE.read_text(encoding="utf-8"))
    deps = doc["services"]["chiezo-app"].get("depends_on") or {}
    assert "chiezo-trigger" not in deps


# ---- CLI ブリッジに渡すもの(既定ではコメントで畳んである) -------------------------

BRIDGES = ("chiezo-bridge-claude", "chiezo-bridge-codex", "chiezo-bridge-antigravity",
           "chiezo-talk-codex")


def _commented_services(
    path: Path, pattern: str = r"chiezo-(?:bridge|talk)-[a-z]+"
) -> dict[str, dict]:
    """コメントで畳んであるブリッジの定義を、外したときの形で読む。

    単体定義は YAML のアンカー(`*claude-credential-volume`)を使うので、そこは
    アンカーの名前の文字列に置き換えて読む(中身は `_anchors` で別に見る)。
    """
    import re

    lines = path.read_text(encoding="utf-8").splitlines()
    out: dict[str, dict] = {}
    i = 0
    while i < len(lines):
        head = re.fullmatch(rf"  #({pattern}):", lines[i])
        if not head:
            i += 1
            continue
        body = [f"{head.group(1)}:"]
        i += 1
        while i < len(lines) and lines[i].startswith("  #  "):
            body.append(lines[i][3:])
            i += 1
        text = re.sub(r"\*([a-z-]+)", r"'*\1'", "\n".join(body))
        out.update(yaml.safe_load(text))
    return out


def _anchors(path: Path) -> dict[str, str]:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    return {k: v for k, v in doc.items() if k.startswith("x-") and isinstance(v, str)}


@pytest.mark.parametrize("path", [BASE, STANDALONE])
def test_bridges_are_defined_where_expected(path: Path):
    assert set(_commented_services(path)) == set(BRIDGES)


@pytest.mark.parametrize("path", [BASE, STANDALONE])
def test_bridges_do_not_get_the_settings_db(path: Path):
    """**ブリッジに設定 DB(state/ そのもの)を渡さない。** 全部の相手の鍵が平文で入っていて、
    中で動くのは道具を持ったエージェントなので、頼み方ひとつで読まれうる。
    渡すのは chiezo-app が書き出した、その相手の分だけの写し(state/bridge/<相手>)。
    """
    anchors = _anchors(path)
    for name, service in _commented_services(path).items():
        for mount in service.get("volumes") or []:
            text = str(mount.get("source") if isinstance(mount, dict) else mount)
            if text.startswith("'*") or text.startswith("*"):
                text = anchors[f"x-{text.strip('*').strip(chr(39))}"]
            host = text.split(":", 1)[0]
            assert not host.rstrip("/").endswith("/state"), f"{name} が設定 DB の置き場をマウントしている"
            assert "settings.db" not in text
            if "/state/" in host:
                assert "/state/bridge/" in host, f"{name} が state/ の中の別のものをマウントしている: {text}"
                assert text.endswith(":ro"), f"{name} の認証情報の写しは読み取り専用で渡すこと"
    assert "state-volume" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("path", [BASE, STANDALONE])
def test_bridges_cannot_reach_the_trigger(path: Path):
    """ブリッジは chiezo-ai にだけ居る。chiezo-app(MCP)には届くが、長期記憶へ書ける
    chiezo-trigger(default にだけ居る)には届かない。"""
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert "chiezo-ai" in (doc.get("networks") or {})
    assert set(doc["services"]["chiezo-app"]["networks"]) == {"default", "chiezo-ai"}
    assert "chiezo-ai" not in (doc["services"]["chiezo-trigger"].get("networks") or ["default"])
    for name, service in _commented_services(path).items():
        assert service.get("networks") == ["chiezo-ai"], f"{name} の networks"


@pytest.mark.parametrize("path", [BASE, STANDALONE])
def test_bridges_go_outside_only_through_the_egress(path: Path):
    """ブリッジの置き場は外へ出られないネットワークで、外へは中継 1 本だけで出る。"""
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert (doc["networks"]["chiezo-ai"] or {}).get("internal") is True
    egress = _commented_services(path, r"chiezo-egress")["chiezo-egress"]
    assert set(egress["networks"]) == {"default", "chiezo-ai"}
    assert egress["command"] == ["python3", "egress_proxy.py"]
    for name, service in _commented_services(path).items():
        env = service.get("environment") or {}
        if isinstance(env, list):
            env = dict(item.split("=", 1) for item in env)
        assert env.get("CHIEZO_BRIDGE_EGRESS") == "http://chiezo-egress:7017", (
            f"{name} が中継を使っていない(外へ出られなくなる)"
        )


@pytest.mark.parametrize("path", [BASE, STANDALONE])
def test_the_credential_copies_are_prepared_by_init(path: Path):
    """マウント元を先に作っておく(無いと Docker が root 所有で作り、app が書けない)。"""
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    command = " ".join(str(x) for x in doc["services"]["chiezo-init"]["entrypoint"])
    assert "/data/state/bridge/claude" in command
    assert "/data/state/bridge/codex" in command


COMFYUI = ROOT / "docker-compose.comfyui.yml"


def test_comfyui_is_pinned_and_the_manager_stays_strict():
    """ComfyUI のイメージは日付つきのタグで固定し、Manager の安全度は起動のたびに normal へ戻す。

    動くタグ(`cu126-slim`)は毎週差し替わる。weak のままの Manager は、画面や API から
    任意の拡張(= 任意のコード)を入れられる。
    """
    import re

    service = yaml.safe_load(COMFYUI.read_text(encoding="utf-8"))["services"]["chiezo-image"]
    tag = service["image"].rsplit(":", 1)[-1].rstrip("}")
    assert re.search(r"-\d{8}$", tag), f"日付つきのタグで固定すること: {service['image']}"
    command = " ".join(service["command"])
    assert "security_level = normal" in command
    assert "/runner-scripts/entrypoint.sh" in command
