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


def test_bilingual_and_season_only_queries_and_bdmv_layout():
    from ptmanager.naming import search_queries

    q1, y1 = search_queries("Formula.1.Drive.to.Survive.S02.2020.Netflix.WEB-DL.4K")
    assert q1 == ["Formula 1 Drive to Survive"]
    assert y1 == 2020

    q2, y2 = search_queries("[泰迪熊 第二季].Ted.2026.S02.Complete.2160p")
    assert "泰迪熊" in q2 and "Ted" in q2
    assert y2 == 2026

    q3, y3 = search_queries("爱情公寓2.iPartment.2011.S02.2160p")
    assert "爱情公寓" in q3 and "iPartment" in q3
    assert y3 == 2011

    q4, y4 = search_queries("Harry.Potter.S01E01.2160p.AMZN.WEB-DL.DDP5.1.Atmos.DV.H.265-FLUX.mkv")
    assert q4 == ["Harry Potter"]
    assert y4 is None

    root = Path("/library")
    bdmv = plan_layout(
        root,
        kind="movie",
        title="爆裂鼓手",
        year=2014,
        files=[
            (Path("/down/Whiplash/BDMV/index.bdmv"), "Whiplash/BDMV/index.bdmv"),
            (Path("/down/Whiplash/BDMV/STREAM/00001.m2ts"), "Whiplash/BDMV/STREAM/00001.m2ts"),
        ],
    )
    assert not isinstance(bdmv, str)
    assert bdmv[0].dest == root / "爆裂鼓手 (2014)" / "BDMV" / "index.bdmv"
    assert bdmv[1].dest == root / "爆裂鼓手 (2014)" / "BDMV" / "STREAM" / "00001.m2ts"
