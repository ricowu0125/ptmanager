from pathlib import Path

from ptmanager.naming import folder_name, parse_episode, parse_release, plan_layout


def test_parse_release_keeps_chinese_title_and_year():
    title, year = parse_release("盗梦空间.2010.1080p.BluRay.x264-GROUP")
    assert title == "盗梦空间"
    assert year == 2010


def test_parse_episode_from_release_name():
    assert parse_episode("Show/Show.S01E02.mkv") == (1, 2)
    assert parse_episode("剧集/第 1 季/第 3 集.mp4") == (1, 3)


def test_movie_and_show_share_one_root_without_type_folder():
    root = Path("/library")
    movie = plan_layout(
        root,
        kind="movie",
        title="盗梦空间",
        year=2010,
        files=[(Path("/down/a.mkv"), "Inception.2010.mkv")],
    )
    show = plan_layout(
        root,
        kind="tv",
        title="曼达洛人",
        year=2019,
        files=[(Path("/down/e.mkv"), "Mandalorian.S01E01.mkv")],
    )
    assert movie[0].dest == root / "盗梦空间 (2010)" / "盗梦空间 (2010).mkv"
    assert show[0].dest == root / "曼达洛人 (2019)" / "第 1 季" / "曼达洛人 S01E01.mkv"
    assert folder_name("盗梦空间", 2010) == "盗梦空间 (2010)"


def test_tv_without_episode_is_rejected():
    result = plan_layout(
        Path("/library"),
        kind="tv",
        title="曼达洛人",
        year=2019,
        files=[(Path("/down/extra.mkv"), "featurette.mkv")],
    )
    assert isinstance(result, str)
    assert "季集" in result
