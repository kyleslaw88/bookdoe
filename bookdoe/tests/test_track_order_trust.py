"""Track tags order the files of an audiobook only when they are contiguous (no wrap, no gaps)."""
import pytest

from app.services import convert_audio, tracks

BOOKS = {
    "18": [11, 12, 13, 14, 15, 16, 1, 2, 3, 4],
    "20": [15, 16, 17, 1, 2, 3, 4, 5, 6, 7],
    "23": [11, 12, 13, 14, 15, 1, 2, 3, 4, 5],
    "17": list(range(1, 11)),
    "19": list(range(6, 16)),
}


def _files(nums):
    return [{"id": f"f{i}", "path": f"/b/Book Ch ({i}).wma", "part_number": None,
             "embedded_json": {"embedded_tags": {"track": str(n)} if n is not None else {}}}
            for i, n in enumerate(nums, 1)]


def _sources(nums):
    return [convert_audio.Source(path=f"/b/Book Ch ({i}).wma", duration=60, codec="wmav2", sample_rate=44100,
                                 channels=2, track=n) for i, n in enumerate(nums, 1)]


@pytest.mark.parametrize("book", ["18", "20", "23"])
def test_wrapped_tags_fall_back_to_filename_order(book, caplog):
    nums = BOOKS[book]
    assert not tracks.track_order_is_trustworthy(nums)
    ordered, basis = convert_audio.order_sources(list(reversed(_sources(nums))))
    assert basis == "filename"
    assert [s.path for s in ordered] == [f"/b/Book Ch ({i}).wma" for i in range(1, 11)]
    got = tracks.sort_files(list(reversed(_files(nums))))
    assert [f["path"] for f in got] == [f"/b/Book Ch ({i}).wma" for i in range(1, 11)]
    assert tracks.part_numbers_from_tracks(_files(nums)) == {}


def test_wrap_reason_is_logged(caplog):
    caplog.set_level("INFO")
    convert_audio.order_sources(_sources(BOOKS["18"]))
    assert "track tags not contiguous: 1-4, 11-16" in caplog.text


@pytest.mark.parametrize("book", ["17", "19"])
def test_contiguous_tags_give_track_order(book):
    nums = BOOKS[book]
    assert tracks.track_order_is_trustworthy(nums)
    ordered, basis = convert_audio.order_sources(list(reversed(_sources(nums))))
    assert basis == "track_tag"
    assert [s.track for s in ordered] == sorted(nums)


def test_book_17_gets_part_numbers_book_19_does_not():
    assert tracks.part_numbers_from_tracks(_files(BOOKS["17"])) == {f"f{i}": i for i in range(1, 11)}
    assert tracks.part_numbers_from_tracks(_files(BOOKS["19"])) == {}


def test_two_files_tracks_2_and_1_use_track_order():
    ordered, basis = convert_audio.order_sources(_sources([2, 1]))
    assert basis == "track_tag" and [s.track for s in ordered] == [1, 2]
    assert [f["id"] for f in tracks.sort_files(_files([2, 1]))] == ["f2", "f1"]


def test_missing_track_tag_uses_filename_order():
    ordered, basis = convert_audio.order_sources(_sources([3, None, 1]))
    assert basis == "filename" and [s.path for s in ordered] == [f"/b/Book Ch ({i}).wma" for i in (1, 2, 3)]
    assert [f["id"] for f in tracks.sort_files(_files([3, None, 1]))] == ["f1", "f2", "f3"]
