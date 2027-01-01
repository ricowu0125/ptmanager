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


def test_extended_video_subtitle_formats_and_dvd_video_ts_layout():
    from ptmanager.naming import SUBTITLE_SUFFIXES, VIDEO_SUFFIXES, is_disc_folder

    for ext in (".mkv", ".mp4", ".avi", ".mov", ".ts", ".m2ts", ".mts", ".tp", ".trp", ".mpg", ".mpeg", ".vob", ".rmvb", ".rm", ".wmv", ".asf", ".flv", ".f4v", ".webm", ".3gp", ".ogv", ".ogm", ".divx", ".iso"):
        assert ext in VIDEO_SUFFIXES
    for ext in (".srt", ".ass", ".ssa", ".vtt", ".sub", ".sup", ".idx", ".mks", ".smi"):
        assert ext in SUBTITLE_SUFFIXES

    title, year = parse_release("Infernal.Affairs.S01E01.HDTV.rmvb")
    assert title == "Infernal Affairs" and year is None
    title2, year2 = parse_release("Old.Classic.1999.DVD.vob")
    assert title2 == "Old Classic" and year2 == 1999

    root = Path("/library")
    rmvb_plan = plan_layout(
        root,
        kind="movie",
        title="无间道",
        year=2002,
        files=[
            (Path("/down/IA.rmvb"), "Infernal.Affairs.2002.rmvb"),
            (Path("/down/IA.vtt"), "Infernal.Affairs.2002.vtt"),
        ],
    )
    assert not isinstance(rmvb_plan, str)
    assert rmvb_plan[0].dest == root / "无间道 (2002)" / "无间道 (2002).rmvb"
    assert rmvb_plan[1].dest == root / "无间道 (2002)" / "无间道 (2002).vtt"

    dvd_files = [
        (Path("/down/Disc/VIDEO_TS/VIDEO_TS.IFO"), "Disc/VIDEO_TS/VIDEO_TS.IFO"),
        (Path("/down/Disc/VIDEO_TS/VTS_01_1.VOB"), "Disc/VIDEO_TS/VTS_01_1.VOB"),
    ]
    assert is_disc_folder([rel for _, rel in dvd_files]) is True
    dvd_plan = plan_layout(root, kind="movie", title="霸王别姬", year=1993, files=dvd_files)
    assert not isinstance(dvd_plan, str)
    assert dvd_plan[0].dest == root / "霸王别姬 (1993)" / "VIDEO_TS" / "VIDEO_TS.IFO"
    assert dvd_plan[1].dest == root / "霸王别姬 (1993)" / "VIDEO_TS" / "VTS_01_1.VOB"


def test_split_movie_pack_handles_trilogy_and_ignores_single_movie_with_extras():
    from ptmanager.naming import split_movie_pack

    trilogy = [
        (Path("/down/1.mkv"), "Infernal.Affairs.Trilogy.2002-2003/Infernal.Affairs.2002.2160p/Infernal.Affairs.2002.2160p.mkv", 21_000),
        (Path("/down/2.mkv"), "Infernal.Affairs.Trilogy.2002-2003/Infernal.Affairs.II.2003.2160p/Infernal.Affairs.II.2003.2160p.mkv", 25_000),
        (Path("/down/3.mkv"), "Infernal.Affairs.Trilogy.2002-2003/Infernal.Affairs.III.2003.2160p/Infernal.Affairs.III.2003.2160p.mkv", 24_000),
    ]
    split = split_movie_pack("Infernal.Affairs.Trilogy.2002-2003.2160p.BluRay.x265.10bit.DTS-WiKi", trilogy)
    assert split is not None
    assert len(split) == 3
    assert [entry_name for entry_name, _ in split] == [
        "Infernal.Affairs.2002.2160p",
        "Infernal.Affairs.II.2003.2160p",
        "Infernal.Affairs.III.2003.2160p",
    ]

    # 扁平三部曲目录（含同名前缀外挂字幕）
    flat_trilogy = [
        (Path("/down/a.mkv"), "Matrix.Trilogy.1999-2003/The.Matrix.1999.mkv", 20_000),
        (Path("/down/a.srt"), "Matrix.Trilogy.1999-2003/The.Matrix.1999.zh.srt", 100),
        (Path("/down/b.mkv"), "Matrix.Trilogy.1999-2003/The.Matrix.Reloaded.2003.mkv", 22_000),
    ]
    flat_split = split_movie_pack("Matrix.Trilogy.1999-2003", flat_trilogy)
    assert flat_split is not None
    assert len(flat_split) == 2
    assert len(flat_split[0][1]) == 2  # 主视频 + 对应字幕
    assert len(flat_split[1][1]) == 1

    # 单电影带花絮或 CD1/CD2 不得被误拆为合集
    with_extra = [
        (Path("/down/main.mkv"), "Inception.2010/Inception.2010.mkv", 20_000),
        (Path("/down/extra.mkv"), "Inception.2010/Featurette.mkv", 500),
    ]
    assert split_movie_pack("Inception.2010.2160p", with_extra) is None

    two_cds = [
        (Path("/down/cd1.mkv"), "Titanic.1997/Titanic.1997.CD1.mkv", 10_000),
        (Path("/down/cd2.mkv"), "Titanic.1997/Titanic.1997.CD2.mkv", 10_000),
    ]
    assert split_movie_pack("Titanic.1997.1080p", two_cds) is None
