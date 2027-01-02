from pathlib import Path

from ptmanager.config import load_config
from ptmanager.main import main


ROOT = Path(__file__).resolve().parents[1]


def test_example_config_loads():
    config = load_config(ROOT / "config.example.yaml")
    assert config.sites[0].id == "example"
    assert config.web.host == "127.0.0.1"
    assert config.hardlink.rules == []
    assert config.hardlink.root == ""
    assert config.library.language == "zh"
    assert config.data_dir == str(ROOT / "data")
    assert config.llm.base_url == "https://api.deepseek.com"
    assert config.llm.api_key == ""
    assert config.llm.model == "deepseek-flash"
    assert config.update.enabled is True
    assert config.update.repository == "https://github.com/ricowu0125/ptmanager.git"
    assert config.http.impersonate == "chrome"
    assert config.http.user_agent == ""
    assert config.scheduler.reseed_hours == 24
    assert config.reseed.pause_seconds == 8
    assert config.reseed.max_hits_per_site == 3
    assert config.reseed.max_locals_per_run == 5
    assert config.reseed.search_cooldown_days == 7
    assert config.qbittorrent.enforce_subfolder is True
    assert config.qbittorrent.tidy_orphans is True


def test_legacy_ptmanager_ua_is_cleared_and_custom_ua_prefix_stripped(tmp_path, monkeypatch):
    legacy = tmp_path / "legacy.yaml"
    legacy.write_text(
        "http:\n"
        '  user_agent: "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36 ptmanager/0.1"\n',
        encoding="utf-8",
    )
    assert load_config(legacy).http.user_agent == ""

    custom = tmp_path / "custom.yaml"
    custom.write_text(
        "http:\n"
        '  user_agent: "User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/134.0.0.0 Safari/537.36"\n',
        encoding="utf-8",
    )
    assert load_config(custom).http.user_agent == (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/134.0.0.0 Safari/537.36"
    )

    monkeypatch.setenv("PT_USER_AGENT", "User-Agent: Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/135.0.0.0")
    blank = tmp_path / "blank.yaml"
    blank.write_text("{}\n", encoding="utf-8")
    assert load_config(blank).http.user_agent == "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/135.0.0.0"


def test_env_fallbacks_and_cookie_header_stripping(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "999:envtoken")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "101, 202")
    monkeypatch.setenv("TMDB_API_KEY", "tmdb-from-env")
    monkeypatch.setenv("PT_HTTP_PROXY", "http://127.0.0.1:7890")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "sites:\n"
        "  - id: s1\n"
        "    name: 测试站\n"
        "    url: https://s1.example\n"
        "    cookie: 'Cookie: uid=1; pass=abc'\n",
        encoding="utf-8",
    )
    config = load_config(cfg_path)
    assert config.telegram.token == "999:envtoken"
    assert config.telegram.allowed_user_ids == [101, 202]
    assert config.tmdb.api_key == "tmdb-from-env"
    assert config.http.proxy == "http://127.0.0.1:7890"
    assert config.sites[0].cookie == "uid=1; pass=abc"


def test_site_url_strips_php_index_path(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "sites:\n"
        "  - id: audiences\n"
        "    name: 观众\n"
        "    url: https://audiences.me/index.php\n",
        encoding="utf-8",
    )
    config = load_config(cfg_path)
    assert config.sites[0].url == "https://audiences.me"


def test_init_writes_config_once(tmp_path):
    target = tmp_path / "config.yaml"
    assert main(["--config", str(target), "init"]) == 0
    assert "qbittorrent:" in target.read_text(encoding="utf-8")
    assert main(["--config", str(target), "init"]) == 0
    assert target.read_text(encoding="utf-8").count("qbittorrent:") == 1
