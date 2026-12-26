from pathlib import Path

from fastapi.testclient import TestClient

from ptmanager.app import build_scheduler, create_app
from ptmanager.config import load_config
from ptmanager.db import Database
from ptmanager.main import main


ROOT = Path(__file__).resolve().parents[1]


def _app(tmp_path: Path, *, rules: bool = False):
    data_dir = tmp_path / "data"
    body = f"""
qbittorrent:
  url: "http://127.0.0.1:9"
  username: ""
  password: ""
web:
  host: "127.0.0.1"
  port: 8787
data_dir: "{data_dir}"
scheduler:
  enabled: false
sites:
  - id: demo
    name: "演示站点"
    url: "https://pt.local"
    cookie: ""
"""
    if rules:
        library = tmp_path / "library"
        body += f"""
hardlink:
  rules:
    - categories: ["movies"]
      dest: "{library}"
"""
    path = tmp_path / "config.yaml"
    path.write_text(body, encoding="utf-8")
    config = load_config(path)
    db = Database(tmp_path / "data" / "pt.db")
    return create_app(config, db, path), path


def test_dashboard_checkin_and_hardlink_actions(tmp_path):
    app, _path = _app(tmp_path)
    client = TestClient(app)
    home = client.get("/")
    assert home.status_code == 200
    assert "PT 管理" in home.text
    assert "演示站点" in home.text
    assert "还没有运行记录" in home.text

    checkin = client.post("/actions/checkin", follow_redirects=True)
    assert checkin.status_code == 200
    assert "未配置 Cookie" in checkin.text
    assert "签到结束" in checkin.text

    hardlink = client.post("/actions/hardlink", follow_redirects=True)
    assert "还没有硬链接规则" in hardlink.text

    missing = client.post("/actions/checkin/missing", follow_redirects=True)
    assert "没有这个站点" in missing.text
    assert client.post("/actions/checkin/bad.id").status_code == 404
    blocked = client.post(
        "/actions/checkin",
        headers={"Origin": "https://evil.example"},
        follow_redirects=False,
    )
    assert blocked.status_code == 403


def test_hardlink_reports_qb_connection_error(tmp_path):
    app, _path = _app(tmp_path, rules=True)
    client = TestClient(app)
    page = client.post("/actions/hardlink", follow_redirects=True)
    assert page.status_code == 200
    assert "qBittorrent" in page.text


def test_busy_lock_is_visible(tmp_path):
    app, _path = _app(tmp_path)
    assert app.state.db.try_lock("checkin", "other")
    client = TestClient(app)
    page = client.post("/actions/checkin", follow_redirects=True)
    assert "正在运行" in page.text


def test_scheduler_jobs_follow_the_example_config(tmp_path):
    config = load_config(ROOT / "config.example.yaml")
    db = Database(tmp_path / "pt.db")
    app = create_app(config, db, ROOT / "config.example.yaml")
    scheduler = build_scheduler(app)
    ids = {job.id for job in scheduler.get_jobs()}
    assert ids == {"checkin", "promote"}


def test_cli_checkin_skips_without_cookie_and_fails_when_the_site_is_down(tmp_path):
    empty = tmp_path / "empty.yaml"
    empty.write_text(
        """
qbittorrent:
  url: "http://127.0.0.1:9"
  username: ""
  password: ""
data_dir: "%s"
sites:
  - id: demo
    name: "演示站点"
    url: "https://pt.local"
    cookie: ""
"""
        % (tmp_path / "data"),
        encoding="utf-8",
    )
    assert main(["--config", str(empty), "checkin"]) == 0

    down = tmp_path / "down.yaml"
    down.write_text(
        """
qbittorrent:
  url: "http://127.0.0.1:9"
  username: ""
  password: ""
data_dir: "%s"
http:
  timeout_seconds: 2
sites:
  - id: hd
    name: "HD"
    url: "http://127.0.0.1:9"
    cookie: "a=b"
"""
        % (tmp_path / "data2"),
        encoding="utf-8",
    )
    assert main(["--config", str(down), "checkin"]) == 1
