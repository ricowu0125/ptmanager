from ptmanager.matcher import plan_match
from ptmanager.models import FileNode


def test_subset_with_the_same_paths_uses_the_existing_directory():
    local = [
        FileNode(("Movie", "a.mkv"), 10, "/d/Movie/a.mkv"),
        FileNode(("Movie", "b.nfo"), 2, "/d/Movie/b.nfo"),
    ]
    remote = [FileNode(("Movie", "a.mkv"), 10)]
    plan = plan_match(local, remote)
    assert plan is not None
    assert plan.mode == "same_layout"
    assert plan.links == ()


def test_different_root_folder_builds_a_mirror_map():
    local = [FileNode(("Movie", "a.mkv"), 10, "/d/Movie/a.mkv")]
    remote = [FileNode(("Other", "a.mkv"), 10)]
    plan = plan_match(local, remote)
    assert plan is not None
    assert plan.mode == "mirror"
    assert plan.links == (("/d/Movie/a.mkv", ("Other", "a.mkv")),)


def test_size_mismatch_and_extra_remote_file_do_not_match():
    local = [FileNode(("Movie", "a.mkv"), 10, "/d/a")]
    assert plan_match(local, [FileNode(("Movie", "a.mkv"), 11)]) is None
    assert plan_match(local, [FileNode(("Movie", "a.mkv"), 10), FileNode(("Movie", "c.mkv"), 3)]) is None


def test_ambiguous_same_size_basename_is_rejected():
    local = [
        FileNode(("A", "a.mkv"), 10, "/d/A/a.mkv"),
        FileNode(("B", "a.mkv"), 10, "/d/B/a.mkv"),
    ]
    assert plan_match(local, [FileNode(("C", "a.mkv"), 10)]) is None


def test_path_traversal_is_rejected():
    local = [FileNode(("Movie", "a.mkv"), 10, "/d/Movie/a.mkv")]
    assert plan_match(local, [FileNode(("..", "a.mkv"), 10)]) is None


def test_wrapped_local_matches_bare_single_file_remote_via_subpath():
    local = [FileNode(("Movie.2024", "Movie.2024.mkv"), 100, "/d/Movie.2024/Movie.2024.mkv")]
    remote = [FileNode(("Movie.2024.mkv",), 100)]
    plan = plan_match(local, remote)
    assert plan is not None
    assert plan.mode == "same_layout"
    assert plan.subpath == "Movie.2024"
