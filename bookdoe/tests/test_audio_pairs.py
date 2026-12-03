"""Two-book MP3 releases (issue #784): recognised, split by listening for book 2 (Whisper) and cutting on a pause."""
from __future__ import annotations

import dataclasses
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from app import db
from app.integrations import downloaders
from app.services import downloads, migration, packs, pairs, releases, scheduler, whisper

import helpers
from test_download_cancel import _client_row
from test_import_idempotent import add_root, prepare_import

TITLES = [
    "A Good Night for Ghosts / Leprechaun in Late Winter by Mary Pope Osborne [ENG / MP3]",
    "Dogs in the Dead of Night / Abe Lincoln at Last! by Mary Pope Osborne [ENG / MP3]",
    "A Ghost Tale for Christmas Time / A Crazy Day with Cobras by Mary Pope Osborne [ENG / MP3]",
    "Hurry Up, Houdini! / High Time for Heroes by Mary Pope Osborne [ENG / MP3]",
]
LLM_TOKEN, WHISPER_TOKEN = "test-llm-token", "test-whisper-token"
A, B = "A Good Night for Ghosts", "Leprechaun in Late Winter"
PAIR = TITLES[0]


def _seg(start, end, text):
    return {"start": start, "end": end, "text": text}


# Part02 as Whisper large-v3-turbo heard it (the real shape: B's title is in one segment).
PART02 = [
    _seg(0.0, 5.0, "Chapter 9."), _seg(5.1, 9.0, "Jack and Annie went on."),
    _seg(656.96, 663.56, "This is Mary Pope Osborne."),
    _seg(663.56, 667.43, "I hope you have enjoyed this unabridged production of Magic"),
    _seg(667.43, 671.56, "Treehouse, book number 42, A Good Night for Ghosts."),
    _seg(673.14, 676.89, "This program was directed by Lewis Milgram, producer Aaron"),
    _seg(677.56, 681.36, "This program was edited at John Marshall Sound."),
    _seg(682.12, 686.00, "Text copyright 2009 by Mary Pope Osborne."),
    _seg(686.58, 690.42, "Production copyright 2009, Random House, Inc."),
    _seg(690.98, 692.46, "All rights reserved."),
    _seg(697.74, 704.28, "Listening Library presents Magic Treehouse, book number 43,"),
    _seg(704.28, 707.32, "Leprechaun in Late Winter."),
    _seg(708.16, 710.82, "This is the author, Mary Pope Osborne."),
]
SPLIT_TITLE = PART02[:-3] + [_seg(697.74, 704.28, "Listening Library presents Magic Treehouse, book number 43, Leprechaun"),
                             _seg(704.28, 707.32, "in late winter."), PART02[-1]]
PART01 = [_seg(0.0, 12.0, "Listening Library presents Magic Treehouse, Book Number 42, A Good Night for Ghosts. This is the author, Mary Pope Osborne."),
          _seg(13.0, 20.0, "Chapter 1.")]
PART03 = [_seg(0.0, 4.0, "Chapter 20."), _seg(1900.0, 1905.0, "Magic Treehouse, book number 43, Leprechaun, in late winter."),
          _seg(1906.0, 1908.0, "All rights reserved.")]
SILENCE_STDERR = """[silencedetect @ 0x1] silence_start: 12.5
[silencedetect @ 0x1] silence_end: 15.1 | silence_duration: 2.6
[silencedetect @ 0x1] silence_start: 696.634966
[silencedetect @ 0x1] silence_end: 698.875034 | silence_duration: 2.240068
"""
SILENCES = [(12.5, 15.1), (696.634966, 698.875034)]
DURATIONS = {"Part01.mp3": 4445.6, "Part02.mp3": 4408.6, "Part03.mp3": 1913.7}


def _cfg(monkeypatch, **kw):
    """Whisper reads its settings through its own module attribute (Settings is frozen)."""
    monkeypatch.setattr(whisper, "settings", dataclasses.replace(whisper.settings, **kw))


def _works(a, b):
    out = []
    for i, t in enumerate((a, b)):
        out.append(migration._find_or_create_stub({"title": t, "author": "Mary Pope Osborne", "identifiers": {}}))
    sid, t = db.uid(), db.now()
    with db.tx() as c:
        c.execute("INSERT INTO series(id,name,created_at,updated_at) VALUES (?,?,?,?)", (sid, "Magic Tree House", t, t))
        for i, wid in enumerate(out):
            c.execute("INSERT INTO series_memberships(work_id,series_id,position) VALUES (?,?,?)", (wid, sid, str(42 + i)))
    return out


def _files(tmp_path):
    d = tmp_path / "parts"
    d.mkdir(exist_ok=True)
    out = []
    for n in DURATIONS:
        (d / n).write_bytes(n.encode() * 20)
        out.append(d / n)
    return out


@pytest.fixture
def listening(monkeypatch):
    """Fake Whisper, ffprobe and silencedetect with the real transcript shape; records what was transcribed."""
    state = {"transcribed": [], "segments": {"Part01.mp3": PART01, "Part02.mp3": PART02, "Part03.mp3": PART03}, "silences": SILENCES, "clips": {}}
    _cfg(monkeypatch, llm_base_url="http://llm.test/v1", whisper_model="whisper")

    def transcribe(src, *, start=None, length=None, tail=None):
        if start is not None or tail is not None:
            state["transcribed"].append((src.name, "clip"))
            return state["clips"].get((src.name, "head" if tail is None else "tail"), [])
        state["transcribed"].append(src.name)
        return state["segments"][src.name]

    monkeypatch.setattr(whisper, "transcribe", transcribe)
    monkeypatch.setattr(packs, "probe_chapters", lambda p: ([], DURATIONS.get(p.name, 100.0)))
    monkeypatch.setattr(pairs, "detect_silences", lambda p: state["silences"])

    def cut(piece, dest, title):
        dest.write_bytes(f"{piece.src.name}|{piece.start}|{piece.end}|{title}".encode())

    monkeypatch.setattr(pairs, "cut_piece", cut)
    state["clips"][("book1-002.mp3", "tail")] = [_seg(0.0, 3.0, "All rights reserved.")]
    state["clips"][("book2-001.mp3", "head")] = [_seg(0.0, 5.0, "Listening Library presents Magic Treehouse, book number 43, Leprechaun in Late Winter.")]
    return state


# --- recognition ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("title", TITLES)
def test_the_four_real_titles_are_recognised_for_either_book(title):
    a, b, author = pairs.split_title(title)
    assert author == "Mary Pope Osborne"
    wa, wb = _works(a, b)
    for wid in (wa, wb):
        got = pairs.pair_works(title, wid, "audiobook")
        assert [got["first"]["work_id"], got["second"]["work_id"]] == [wa, wb]


def test_recognition_needs_both_books_by_that_author_in_one_series_and_an_mp3_audiobook():
    wa, wb = _works(A, B)
    assert pairs.pair_works(PAIR, wa, "ebook") is None
    assert pairs.pair_works(PAIR.replace("MP3", "M4B"), wa, "audiobook") is None
    assert pairs.pair_works(PAIR.replace("Mary Pope Osborne", "Someone Else"), wa, "audiobook") is None
    assert pairs.pair_works("Leprechaun in Late Winter by Mary Pope Osborne [ENG / MP3]", wb, "audiobook") is None
    other = migration._find_or_create_stub({"title": "Unrelated Wanted Book", "author": "Mary Pope Osborne", "identifiers": {}})
    assert pairs.pair_works(PAIR, other, "audiobook") is None   # the wanted work is neither title


def test_a_title_with_no_second_work_in_the_catalogue_is_not_a_pair():
    wa = migration._find_or_create_stub({"title": A, "author": "Mary Pope Osborne", "identifiers": {}})
    assert pairs.pair_works(PAIR, wa, "audiobook") is None


# --- finding the announcement ----------------------------------------------------------------------------------

def test_title_hits_tolerate_spelling_commas_and_a_title_split_over_two_segments():
    assert pairs.title_hits(PART02, B) == [11]
    assert pairs.title_hits(SPLIT_TITLE, B) == [10]   # begins in the segment that ends on "Leprechaun"
    halves = [_seg(0, 3, "book number 43, Leprechaun in"), _seg(3, 6, "late winter.")]
    assert pairs.title_hits(halves, B) == [0]
    assert pairs.title_hits(PART01, B) == []


def _found(segments, **kw):
    kw.setdefault("first_part", False)
    return pairs.find_announcements(segments, A, B, **kw)


def test_announcement_starts_at_its_first_word_not_at_the_title():
    [got] = _found(PART02)
    assert got["start"] == 697.74
    assert _found(SPLIT_TITLE)[0]["start"] == 697.74
    assert _found(PART01, first_part=True) == []


def test_a_title_heard_in_the_first_60_seconds_of_the_first_part_is_the_opening():
    opening = [_seg(2.0, 9.0, f"Listening Library presents Magic Treehouse, {B}, a preview.")]
    assert _found(opening, first_part=True) == []
    assert _found(opening)[0]["start"] == 2.0


# The real transcripts of the 42-43 release (issue #788), as heard on the live 24 kbit/s down-mix.
LIVE_PART02 = [
    _seg(664.20, 667.37, "I hope you have enjoyed this unabridged production of Magic"),
    _seg(667.37, 669.72, "Treehouse, book number 42."), _seg(670.28, 671.96, "A good night for ghosts."),
    _seg(672.96, 676.72, "This program was directed by Louis Milgram, producer Aaron"),
    _seg(677.56, 681.34, "This program was edited at John Marshall Sound."),
    _seg(682.14, 686.00, "Text copyright 2009 by Mary Pope Osborne."),
    _seg(686.58, 690.42, "Production copyright 2009, Random House, Inc."), _seg(690.98, 692.48, "All rights reserved."),
    _seg(692.48, 704.28, "Listening Library presents Magic Treehouse, book number 43."),
    _seg(705.34, 717.90, "A few years ago, I visited County Galway in Ireland."),
]
LIVE_PART03 = [
    _seg(1875.58, 1877.46, "This is Mary Pope Osborne."),
    _seg(1877.46, 1881.38, "I hope you have enjoyed this unabridged production of Magic"),
    _seg(1881.38, 1886.46, "Treehouse book number 43, Leprechaun in late winter."),
    _seg(1887.18, 1892.16, "This program was directed by Louis Milgram, executive"),
]
VARIANT_PART03 = [
    _seg(1873.0, 1875.5, "This is Mary Pope Osborne."),
    _seg(1875.58, 1876.50, "I hope you have enjoyed this unabridged production of Magic"),
    _seg(1876.63, 1883.74, "Treehouse, book number 43,"), _seg(1884.50, 1886.40, "Leprechaun, in late winter."),
]
LIVE_SILENCES = [(640.0, 642.5), (696.634966, 698.875034)]


def test_live_part02_has_the_announcement_without_the_title_and_cuts_in_the_pause():
    assert pairs.title_hits(LIVE_PART02, B) == []
    [got] = _found(LIVE_PART02, first_number=42, second_number=43)
    assert got["start"] == 692.48 and got["closing_end"] == 692.48
    cut = pairs.cut_point(got, LIVE_SILENCES)
    assert 696.63 < cut < 698.88
    # #800: the spoken number is not compared with a position, so none is needed
    assert _found(LIVE_PART02)[0]["start"] == 692.48


def test_live_part02_cut_lands_inside_the_announcement_not_in_the_text_after_it():
    [got] = _found(LIVE_PART02, first_number=42, second_number=43)
    assert got["end"] == 704.28
    # a later pause inside book 43's first sentence (the 712.7 s cut of the live import) is not a candidate
    assert pairs.cut_point(got, LIVE_SILENCES + [(711.5, 713.98)]) < 704.28


def test_hand_trial_part02_with_the_title_split_over_two_segments_gives_the_same_cut():
    hand = [s for s in LIVE_PART02 if s["start"] < 692] + [
        _seg(697.74, 704.28, "Listening Library presents Magic Treehouse, book number 43,"),
        _seg(704.28, 707.32, "Leprechaun in Late Winter."), _seg(708.16, 710.82, "This is the author, Mary Pope Osborne.")]
    for kw in ({}, {"first_number": 42, "second_number": 43}):
        [got] = _found(hand, **kw)
        assert got["start"] == 697.74
        assert 696.63 < pairs.cut_point(got, LIVE_SILENCES) < 698.88


def test_the_credits_of_book_b_are_not_an_announcement():
    assert _found(LIVE_PART03, first_number=42, second_number=43) == []
    assert _found(VARIANT_PART03, first_number=42, second_number=43) == []
    assert _found(LIVE_PART03) == []


def test_book_numbers_may_be_spoken_and_treehouse_spelling_does_not_matter():
    spoken = [_seg(690.0, 693.0, "All rights reserved."), _seg(700.0, 706.0, "Listening Library presents Magic Tree House, book number forty-three.")]
    assert _found(spoken, second_number=43)[0]["start"] == 700.0 and pairs.number_forms(43) == ["43", "forty three"]


def test_a_part_that_fails_the_closing_check_is_dropped_not_raised():
    no_closing = [_seg(10.0, 20.0, "Chapter 3."), _seg(697.74, 704.28, "Listening Library presents Magic Treehouse, book number 43.")]
    assert _found(no_closing, second_number=43) == []


def test_silence_output_parses_and_the_cut_is_the_middle_of_the_one_pause_between_closing_and_announcement():
    assert pairs.parse_silences(SILENCE_STDERR) == [(12.5, 15.1), (696.634966, 698.875034)]
    found = {"start": 692.48, "end": 704.28, "closing_end": 692.48, "text": "Listening Library presents"}
    cut = pairs.cut_point(found, SILENCES)
    assert cut == pytest.approx(697.755, abs=0.001)
    assert pairs.cut_point(found, [(12.5, 15.1)]) is None             # none between closing and announcement
    assert pairs.cut_point(found, [(696.0, 697.0)]) is None            # shorter than 1.5 s


def test_with_several_pauses_word_times_pick_the_one_before_the_first_word(monkeypatch):
    found = {"start": 692.48, "end": 704.28, "closing_end": 692.48, "text": "Listening Library presents Magic Treehouse"}
    gaps = [(694.0, 696.0), (698.0, 701.0)]
    words = [{"start": 0.5, "end": 1.0, "word": "Listening"}, {"start": 1.0, "end": 1.4, "word": "Library"}]   # clip begins at 689.0
    monkeypatch.setattr(whisper, "transcribe_words", lambda *a, **k: [{**w, "start": w["start"] + 7.0, "end": w["end"] + 7.0} for w in words])
    assert pairs.cut_point(found, gaps, Path("p.mp3")) == pytest.approx(695.0)   # the first word is heard at 696.5
    monkeypatch.setattr(whisper, "transcribe_words", lambda *a, **k: None)
    assert pairs.cut_point(found, gaps, Path("p.mp3")) == pytest.approx(695.0)     # the earliest


# --- planning, assignment, refusals ----------------------------------------------------------------------------

def _live(listening):
    listening["segments"] = {"Part01.mp3": PART01, "Part02.mp3": LIVE_PART02, "Part03.mp3": LIVE_PART03}
    listening["silences"] = LIVE_SILENCES


def test_all_parts_are_transcribed_and_the_one_candidate_is_in_part02(tmp_path, listening):
    _live(listening)
    files = _files(tmp_path)
    first, second = pairs.plan(files, A, B, first_number=42, second_number=43)
    assert sorted(listening["transcribed"]) == ["Part01.mp3", "Part02.mp3", "Part03.mp3"]
    assert [p.src.name for p in first] == ["Part01.mp3", "Part02.mp3"] and [p.src.name for p in second] == ["Part02.mp3", "Part03.mp3"]
    cut = first[1].end
    assert 696.63 < cut < 698.88 and first[1].start is None and second[0].start == cut and second[0].end is None
    assert first[0].start is None and first[0].end is None


def test_a_failing_candidate_in_one_part_does_not_hide_a_good_one_in_another(tmp_path, listening):
    listening["segments"]["Part03.mp3"] = [_seg(1900.0, 1905.0, "Magic Treehouse, book number 43, Leprechaun in late winter."),
                                           _seg(1906.0, 1908.0, "Chapter 20.")]
    first, second = pairs.plan(_files(tmp_path), A, B)     # Part03's mention has no closing before it: dropped
    assert [p.src.name for p in second] == ["Part02.mp3", "Part03.mp3"]


def test_two_passing_candidates_are_a_refusal(tmp_path, listening):
    listening["segments"]["Part03.mp3"] = [_seg(0.5, 1.0, "x"), _seg(1880.0, 1884.0, "All rights reserved."),
                                           _seg(1885.0, 1895.0, f"Listening Library presents Magic Treehouse, book number 43, {B}.")]
    with pytest.raises(pairs.PairRefusal, match="2 times"):
        pairs.plan(_files(tmp_path), A, B)


def test_an_announcement_within_5_seconds_of_a_part_start_assigns_whole_files(tmp_path, listening):
    listening["segments"]["Part02.mp3"] = [_seg(0, 5, "Chapter 9.")]
    listening["segments"]["Part03.mp3"] = [_seg(0.4, 6.0, f"Listening Library presents Magic Treehouse, book number 43, {B}."), _seg(6.0, 9.0, "Chapter 1.")]
    first, second = pairs.plan(_files(tmp_path), A, B)
    assert [(p.src.name, p.start, p.end) for p in first] == [("Part01.mp3", None, None), ("Part02.mp3", None, None)]
    assert [(p.src.name, p.start, p.end) for p in second] == [("Part03.mp3", None, None)]


def test_an_announcement_in_the_first_part_is_not_book_2(tmp_path, listening):
    listening["segments"] = {"Part01.mp3": [_seg(100.0, 110.0, "All rights reserved."), _seg(111.0, 120.0, f"Listening Library presents {B}.")],
                             "Part02.mp3": [_seg(0, 5, "Chapter 9.")], "Part03.mp3": [_seg(0, 5, "Chapter 9.")]}
    with pytest.raises(pairs.PairRefusal, match="not announced in any part"):
        pairs.plan(_files(tmp_path), A, B)


def test_refuses_when_book_b_is_not_found_or_there_is_no_pause_or_whisper_fails(tmp_path, listening):
    files = _files(tmp_path)
    listening["silences"] = [(12.5, 15.1)]
    with pytest.raises(pairs.PairRefusal, match="No pause"):
        pairs.plan(files, A, B)
    for n in listening["segments"]:
        listening["segments"][n] = [_seg(0, 5, "Chapter 9.")]
    with pytest.raises(pairs.PairRefusal, match="not announced in any part"):
        pairs.plan(files, A, B)

    def down(*a, **k):
        raise whisper.WhisperError("Transcription failed: 403")
    listening["segments"] = {}
    whisper_t = whisper.transcribe
    try:
        whisper.transcribe = down
        with pytest.raises(pairs.PairRefusal, match="403"):
            pairs.plan(files, A, B)
    finally:
        whisper.transcribe = whisper_t


def test_split_release_cuts_both_books_into_scratch_and_checks_both_sides(tmp_path, listening):
    first, second = pairs.split_release(_files(tmp_path), A, B, tmp_path / "scratch")
    assert [p.name for p in first] == ["book1-001.mp3", "book1-002.mp3"] and len(second) == 2
    assert first[0].read_bytes().endswith(f"|{A}".encode()) and second[0].read_bytes().endswith(f"|{B}".encode())
    assert ("book1-002.mp3", "clip") in listening["transcribed"] and ("book2-001.mp3", "clip") in listening["transcribed"]


def test_the_post_cut_check_refuses_when_either_side_is_wrong(tmp_path, listening):
    listening["clips"][("book2-001.mp3", "head")] = [_seg(0.0, 5.0, "Chapter 3. The dream.")]
    with pytest.raises(pairs.PairRefusal, match="first 20 s of book 2"):
        pairs.split_release(_files(tmp_path), A, B, tmp_path / "s1")
    listening["clips"][("book2-001.mp3", "head")] = [_seg(0.0, 5.0, f"Magic Treehouse, book number 43, {B}.")]
    listening["clips"][("book1-002.mp3", "tail")] = [_seg(0.0, 5.0, "Jack gasped. Then")]
    with pytest.raises(pairs.PairRefusal, match="last 30 s of book 1"):
        pairs.split_release(_files(tmp_path), A, B, tmp_path / "s2")


def test_the_post_cut_check_does_not_need_the_title(tmp_path, listening):
    listening["clips"][("book2-001.mp3", "head")] = [_seg(0.0, 5.0, "Listening Library presents Magic Treehouse, book number 43.")]
    listening["clips"][("book1-002.mp3", "tail")] = [_seg(0.0, 5.0, "Treehouse, book number 42.")]
    pairs.split_release(_files(tmp_path), A, B, tmp_path / "s", first_number=42, second_number=43)
    listening["clips"][("book1-002.mp3", "tail")] = [_seg(0.0, 5.0, "Jack gasped.")]
    with pytest.raises(pairs.PairRefusal, match="last 30 s"):
        pairs.split_release(_files(tmp_path), A, B, tmp_path / "s2", first_number=42, second_number=43)


def test_check_cut_head_accepts_any_book_number_without_the_title_and_refuses_otherwise(tmp_path, listening):
    first, second = tmp_path / "a.mp3", tmp_path / "b.mp3"
    first.write_bytes(b"x"), second.write_bytes(b"x")
    listening["segments"].update({"a.mp3": [], "b.mp3": []})
    listening["clips"][("a.mp3", "tail")] = [_seg(0.0, 3.0, "All rights reserved.")]
    listening["clips"][("b.mp3", "head")] = [_seg(0.0, 5.0, "Magic Treehouse, book number 43.")]
    pairs.check_cut(first, second, A, B)
    listening["clips"][("b.mp3", "head")] = [_seg(0.0, 5.0, "Chapter 1. Leaping leprechauns.")]
    with pytest.raises(pairs.PairRefusal, match="Check after the cut failed: the first 20 s of book 2"):
        pairs.check_cut(first, second, A, B)


# --- Whisper -------------------------------------------------------------------------------------------------

def test_whisper_posts_multipart_verbose_json_with_the_whisper_key_and_returns_segments(tmp_path, monkeypatch):
    _cfg(monkeypatch, llm_base_url="http://llm.test/v1", whisper_model="whisper", llm_api_key=LLM_TOKEN, whisper_api_key="")
    seen = {}

    def handler(request):
        seen["url"], seen["auth"], seen["body"] = str(request.url), request.headers["authorization"], request.read()
        return httpx.Response(200, json={"segments": [{"start": 1.0, "end": 2.5, "text": " Hello. "}]})

    real = httpx.Client
    monkeypatch.setattr(whisper.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(whisper, "downmix", lambda src, dest, **k: dest.write_bytes(b"MP3"))
    assert whisper.transcribe(tmp_path / "x.mp3") == [{"start": 1.0, "end": 2.5, "text": "Hello."}]
    assert seen["url"] == "http://llm.test/v1/audio/transcriptions" and seen["auth"] == f"Bearer {LLM_TOKEN}"
    assert b'name="model"' in seen["body"] and b"verbose_json" in seen["body"] and b"whisper" in seen["body"]
    _cfg(monkeypatch, whisper_api_key=WHISPER_TOKEN)
    whisper.transcribe(tmp_path / "x.mp3")
    assert seen["auth"] == f"Bearer {WHISPER_TOKEN}"


def test_downmix_is_mono_16k_low_bitrate(tmp_path, monkeypatch):
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = cmd
        open(cmd[-1], "wb").write(b"x")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(whisper.convert_audio, "tool", lambda n: n)
    monkeypatch.setattr(whisper.subprocess, "run", run)
    whisper.downmix(tmp_path / "p.mp3", tmp_path / "o.mp3")
    cmd = seen["cmd"]
    assert cmd[cmd.index("-ac") + 1] == "1" and cmd[cmd.index("-ar") + 1] == "16000" and cmd[cmd.index("-b:a") + 1] == "24k"


def test_whisper_not_configured_refuses_transcription(monkeypatch):
    _cfg(monkeypatch, whisper_model="")
    assert not whisper.configured()
    with pytest.raises(whisper.WhisperError, match="not configured"):
        whisper.transcribe(Path("/nonexistent.mp3"))


# --- scoring and the wanted search -----------------------------------------------------------------------------

def _scored(wid, monkeypatch, model):
    _cfg(monkeypatch, llm_base_url="http://llm.test/v1", whisper_model=model)
    return releases.score_release(wid, "audiobook", {"guid": "g", "title": PAIR, "download_url": "x", "size": 1}, None)


def test_without_whisper_the_pair_is_rejected_and_with_it_the_pair_is_accepted(monkeypatch):
    wa, _ = _works(A, B)
    _, _, rejected, parsed = _scored(wa, monkeypatch, "")
    assert parsed["pair"] and any("Whisper is not configured" in r for r in rejected)
    _, comps, rejected, parsed = _scored(wa, monkeypatch, "whisper")
    assert parsed["pair"] and not rejected and any(c["label"] == "Two-book release covers this book" for c in comps)


def _rel(wid, title, guid):
    rid = db.uid()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO releases(id,work_id,asset_kind,indexer_guid,protocol,raw_title,download_url,rejected,score,created_at) VALUES (?,?,?,?,?,?,?,0,90,?)",
            (rid, wid, "audiobook", guid, "torrent", title, "http://idx.test/1", db.now()))
    return rid


def test_wanted_search_grabs_the_pair_only_when_no_single_book_release_exists(monkeypatch):
    wa, _ = _works(A, B)
    helpers.want(wa, "audiobook")
    _client_row("transmission")
    adds = []
    monkeypatch.setattr(downloaders, "add", lambda c, rel: adds.append(rel["raw_title"]) or {"ok": True, "id": f"h{len(adds)}"})
    single_t = f"{A} by Mary Pope Osborne [ENG / MP3]"
    pair = {"id": _rel(wa, PAIR, "gp"), "rejected": False, "score": 150, "title": PAIR, "parsed": {"pair": True}}
    single = {"id": _rel(wa, single_t, "gs"), "rejected": False, "score": 120, "title": single_t, "parsed": {}}
    monkeypatch.setattr(scheduler.releases, "search_releases", lambda w, k, automatic=False: {"items": [pair, single]})
    assert scheduler._wanted_search()["grabbed"] == 1
    assert adds == [single_t]
    helpers.want(wa, "audiobook")
    with db.tx() as c:
        c.execute("UPDATE downloads SET state='failed'")
        c.execute("DELETE FROM wanted_search_state")
    monkeypatch.setattr(scheduler.releases, "search_releases", lambda w, k, automatic=False: {"items": [pair]})
    assert scheduler._wanted_search()["grabbed"] == 1
    assert adds[-1] == PAIR


# --- import ----------------------------------------------------------------------------------------------------

def _pair_download(tmp_path, listening, with_other_asset=True):
    wa, wb = _works(A, B)
    aid = helpers.want(wa, "audiobook")
    bid = helpers.want(wb, "audiobook") if with_other_asset else None
    cid = _client_row("transmission")
    rid, did, t = _rel(wa, PAIR, "gp"), db.uid(), db.now()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO downloads(id,work_id,asset_id,release_id,client_id,client_download_id,state,protocol,source_title,progress,added_at,updated_at)"
            " VALUES (?,?,?,?,?,?,'completed','torrent',?,1,?,?)", (did, wa, aid, rid, cid, "hash", PAIR, t, t))
    add_root(tmp_path / "audio", "managed", "audiobook")
    src = prepare_import(tmp_path, did, list(DURATIONS), {n: n.encode() * 30 for n in DURATIONS})
    return did, wa, wb, aid, bid, src


def test_import_files_each_book_under_its_own_work_and_only_reads_the_download(tmp_path, listening):
    did, wa, wb, aid, bid, src = _pair_download(tmp_path, listening)
    before = {p.name: p.read_bytes() for p in src.iterdir()}
    assert downloads.import_completed(did)["files"]
    mine = [r["path"] for r in db.all("SELECT path FROM media_files WHERE asset_id=? ORDER BY part_number", (aid,))]
    theirs = [r["path"] for r in db.all("SELECT path FROM media_files WHERE asset_id=? ORDER BY part_number", (bid,))]
    assert len(mine) == 2 and len(theirs) == 2
    assert open(mine[1], "rb").read().startswith(b"Part02.mp3|None|697.75") and open(mine[1], "rb").read().endswith(f"|{A}".encode())
    assert open(theirs[0], "rb").read().startswith(b"Part02.mp3|697.75") and open(theirs[0], "rb").read().endswith(f"|{B}".encode())
    assert open(theirs[1], "rb").read().startswith(b"Part03.mp3|None|None")
    assert A in mine[0] and B in theirs[0]
    assert db.one("SELECT status FROM media_assets WHERE id=?", (aid,))["status"] == "owned"
    assert db.one("SELECT status FROM media_assets WHERE id=?", (bid,))["status"] == "owned"
    assert {p.name: p.read_bytes() for p in src.iterdir()} == before
    assert not [p for p in (tmp_path / "audio").iterdir() if p.name.startswith(".bookdoe-pair")]


def test_import_makes_an_audiobook_slot_for_the_other_book_when_it_has_none(tmp_path, listening):
    did, wa, wb, aid, bid, src = _pair_download(tmp_path, listening, with_other_asset=False)
    downloads.import_completed(did)
    row = db.one("SELECT a.status,a.monitored,(SELECT COUNT(*) FROM media_files f WHERE f.asset_id=a.id) n FROM media_assets a WHERE a.work_id=? AND a.kind='audiobook'", (wb,))
    assert (row["status"], row["monitored"], row["n"]) == ("owned", 0, 2)


def test_a_refused_split_imports_nothing_and_says_why_in_the_queue(tmp_path, listening):
    did, wa, wb, aid, bid, src = _pair_download(tmp_path, listening)
    listening["silences"] = []
    with pytest.raises(ValueError, match="No pause"):
        downloads.import_completed(did)
    row = db.one("SELECT state,error FROM downloads WHERE id=?", (did,))
    assert row["state"] == "import_failed" and "No pause" in row["error"]
    assert db.one("SELECT COUNT(*) n FROM media_files")["n"] == 0
    assert db.one("SELECT status FROM media_assets WHERE id=?", (aid,))["status"] != "owned"
    assert not [p for p in (tmp_path / "audio").iterdir() if p.name.startswith(".bookdoe-pair")]
    # our split failed, not the release: no blocklist row, the normal no-match cooldown instead
    assert db.one("SELECT COUNT(*) n FROM blocklist")["n"] == 0
    assert db.one("SELECT status FROM media_assets WHERE id=?", (aid,))["status"] == "missing"
    state = db.one("SELECT misses,last_outcome,next_eligible_at FROM wanted_search_state WHERE asset_id=?", (aid,))
    assert (state["misses"], state["last_outcome"]) == (1, "no_match") and state["next_eligible_at"] > db.now()


def test_a_download_that_fails_for_another_reason_is_still_blocklisted(tmp_path, listening, monkeypatch):
    did, wa, wb, aid, bid, src = _pair_download(tmp_path, listening)
    monkeypatch.setattr(pairs, "split_release", lambda *a, **k: (_ for _ in ()).throw(ValueError("disk full")))
    with pytest.raises(ValueError, match="disk full"):
        downloads.import_completed(did)
    assert db.one("SELECT COUNT(*) n FROM blocklist")["n"] == 1


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg not installed")
def test_real_ffmpeg_finds_the_pause_and_cuts_there(tmp_path):
    src = tmp_path / "p.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=f=440:d=4", "-f", "lavfi", "-i", "anullsrc=r=22050:cl=mono:d=2.5",
                    "-f", "lavfi", "-i", "sine=f=660:d=4", "-filter_complex", "[0][1][2]concat=n=3:v=0:a=1", "-ar", "22050", "-ac", "1", str(src)], check=True)
    gaps = pairs.detect_silences(src)
    assert len(gaps) == 1 and 3.8 < gaps[0][0] < 4.2
    cut = pairs.cut_point({"start": 7.0, "end": 9.0, "closing_end": 3.5, "text": "x"}, gaps)
    out = tmp_path / "b.mp3"
    pairs.cut_piece(pairs.Piece(src, cut, None), out, B)
    assert 4.5 < packs.probe_chapters(out)[1] < 6.0  # 4 s of tone + half the 2.5 s pause


# --- #792: the 42-43 import found no announcement of book 43 in Part02 ----------------------------------------

def test_the_issue_784_part02_gives_two_works_split_inside_part02(tmp_path, listening, caplog):
    caplog.set_level("INFO")
    first, second = pairs.plan(_files(tmp_path), A, B, first_number=42, second_number=43)
    assert [p.src.name for p in first] == ["Part01.mp3", "Part02.mp3"] and [p.src.name for p in second] == ["Part02.mp3", "Part03.mp3"]
    assert 696.63 < first[1].end < 698.88 and second[0].start == first[1].end
    lines = [r.getMessage() for r in caplog.records]
    for part in ("Part01.mp3", "Part02.mp3", "Part03.mp3"):
        assert any(part in m and "segments" in m for m in lines), part
    assert any(f"Part02.mp3: {len(PART02)} segments, 1 announcement(s)" in m for m in lines)


@pytest.mark.parametrize("announce", [
    [_seg(692.48, 696.0, "Listening Library presents"), _seg(697.74, 704.28, "Magic Treehouse, book number 43.")],
    [_seg(692.48, 696.0, "Listening Library presents Magic Treehouse,"), _seg(697.74, 700.0, "book number"), _seg(700.0, 704.28, "43.")],
    [_seg(692.48, 704.28, "Listening Library, Magic Tree House, book 43.")],
    [_seg(692.48, 704.28, "Listening Library presents Magic Tree House, book number forty-three.")],
])
def test_the_announcement_is_found_however_whisper_splits_it(announce):
    part = [s for s in LIVE_PART02 if s["start"] < 692] + [_seg(690.98, 692.48, "All rights reserved.")] + announce
    [got] = _found(part, first_number=42, second_number=43)
    assert got["start"] == 692.48
    assert 696.63 < pairs.cut_point(got, LIVE_SILENCES) < 698.88


def test_a_transcription_logs_one_line_with_part_window_and_result(tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO")
    _cfg(monkeypatch, llm_base_url="http://llm.test/v1", whisper_model="whisper")
    real = httpx.Client
    monkeypatch.setattr(whisper.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"segments": [{"start": 1.0, "end": 2.5, "text": "Hi."}]})), **kw))
    monkeypatch.setattr(whisper, "downmix", lambda src, dest, **k: dest.write_bytes(b"MP3"))
    whisper.transcribe(tmp_path / "Part02.mp3")
    whisper.transcribe(tmp_path / "Part02.mp3", start=0.0, length=20.0)
    whisper.transcribe(tmp_path / "Part01.mp3", tail=30.0)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("whisper:")]
    assert lines == ["whisper: Part02.mp3 (whole part): 1 segments, last ends at 2.5 s",
                     "whisper: Part02.mp3 (0 s + 20 s): 1 segments, last ends at 2.5 s",
                     "whisper: Part01.mp3 (last 30 s): 1 segments, last ends at 2.5 s"]


# Part02 of the 42-43 release where the title is in a segment of its own, followed by more speech (#792 overseer note).
@pytest.mark.parametrize("announce", [
    [_seg(697.74, 704.28, "Listening Library presents Magic Treehouse, book number 43,"), _seg(704.28, 707.32, "Leprechaun in Late Winter."),
     _seg(708.16, 710.82, "This is the author, Mary Pope Osborne."), _seg(711.0, 716.0, "This program was directed by nobody in this story.")],
    [_seg(697.74, 704.28, "Listening Library presents Magic Treehouse, book number 43,"), _seg(704.28, 705.0, "Leprechaun"),
     _seg(705.0, 706.0, "in"), _seg(706.0, 707.32, "late winter.")],
    [_seg(697.74, 704.28, "Listening Library presents Magic Treehouse, book number 43,"), _seg(704.28, 707.32, "Leprechan in late winter.")],
])
@pytest.mark.parametrize("numbers", [{}, {"first_number": 42, "second_number": 43}])
def test_the_title_in_the_next_segment_is_joined_and_the_announcement_beats_the_credits_rule(announce, numbers):
    part = [s for s in PART02 if s["start"] < 692] + announce
    [got] = _found(part, **numbers)
    assert got["start"] == 697.74
    assert 696.63 < pairs.cut_point(got, LIVE_SILENCES) < 698.88


def test_a_part_without_announcement_logs_the_segments_near_a_mention(caplog):
    segs = [{"start": 0.0, "end": 5.0, "text": "Far away."},
            {"start": 100.0, "end": 104.0, "text": "Magic Treehouse, book number 43,"},
            {"start": 104.5, "end": 107.0, "text": "something else"}]
    with caplog.at_level("INFO"):
        pairs._log_near_mentions("Part02.mp3", segs, "Leprechaun in late winter")
    text = caplog.text
    assert "book number 43" in text and "something else" in text and "Far away" not in text


def test_closing_credits_naming_listening_library_beside_a_mention_are_still_dropped(caplog):
    part = [_seg(1870.0, 1874.0, "I hope you have enjoyed this unabridged production of Magic"),
            _seg(1876.0, 1880.0, "Listening Library, a division of Random House."),
            _seg(1881.0, 1885.0, "Treehouse, book number 43, Leprechaun in late winter."),
            _seg(1891.0, 1894.0, "All rights reserved.")]
    with caplog.at_level("INFO"):
        assert _found(part, first_number=42, second_number=43) == []
    assert "a mention inside closing credits" in caplog.text


def test_plan_logs_the_segments_near_a_mention_when_a_part_has_no_announcement(tmp_path, listening, caplog):
    listening["segments"] = {"Part01.mp3": PART01, "Part02.mp3": PART02, "Part03.mp3": [_seg(0.0, 4.0, "Chapter 20."),
                             _seg(100.0, 104.0, "Magic Treehouse, book number 43,"), _seg(104.5, 107.0, "unrelated words")]}
    listening["silences"] = LIVE_SILENCES
    with caplog.at_level("INFO"):
        pairs.plan(_files(tmp_path), A, B, first_number=42, second_number=43)
    assert "Part03.mp3: near a mention 104.50-107.00 s 'unrelated words'" in caplog.text


# --- #797: the opening of book 43 is found by its number when no series positions are known -----------------

def test_release_numbers_come_from_the_release_name():
    assert pairs.release_numbers("Magic Tree House Books 42 & 43 by Mary Pope Osborne [ENG / MP3]") == (42, 43)
    assert pairs.release_numbers("Magic Tree House Books 42-43") == (42, 43)
    assert pairs.release_numbers("Books 43 & 42") is None
    assert pairs.release_numbers(PAIR) is None


def test_pair_works_takes_the_numbers_from_the_release_name_when_the_series_has_no_positions():
    wa, wb = _works(A, B)
    with db.tx() as c:
        c.execute("UPDATE series_memberships SET position=NULL")
    got = pairs.pair_works(PAIR, wb, "audiobook", names=("", "Magic Tree House Books 42 & 43"))
    assert (got["first"]["number"], got["second"]["number"]) == (42, 43)


def test_live_42_43_segments_give_two_works_split_at_the_opening_of_43():
    first, second = pairs.release_numbers("Magic Tree House Books 42 & 43")
    kw = {"first_number": first, "second_number": second}
    part02 = [_seg(664.20, 669.72, "I hope you have enjoyed this unabridged production of Magic Treehouse, book number 42.")] + \
        [s for s in LIVE_PART02 if s["start"] >= 690]
    [opening] = _found(part02, **kw)
    assert opening["start"] == 692.48
    assert _found(LIVE_PART03, **kw) == []
    assert _found([_seg(1877.0, 1886.0, "I hope you have enjoyed this unabridged production of Magic Treehouse book number 43, Leprechaun in late winter.")], **kw) == []


# --- #800: the real 42-43 release; the catalogue says 14 and 15, the recording says 42 and 43 -----------------

REAL_DIR = "Mary Pope Osborne - Magic Tree House 42-43"
REAL_FILES = [f"Magic Tree House Collection, Books 42 & 43-Part0{n}.mp3" for n in (1, 2, 3)]
REAL_CLOSING = _seg(664.20, 669.72, "I hope you have enjoyed this unabridged production of Magic Treehouse, book number 42.")
REAL_OPENING = _seg(692.48, 704.28, "Listening Library presents Magic Treehouse, book number 43.")
REAL_PART02 = [REAL_CLOSING, _seg(690.98, 692.48, "All rights reserved."), REAL_OPENING]


def test_release_numbers_come_from_folder_and_file_names_too():
    assert pairs.release_numbers(REAL_DIR) == (42, 43)
    assert pairs.release_numbers(REAL_FILES[1]) == (42, 43)
    assert pairs.release_numbers("Magic Tree House Collection 2009-2010") is None


def test_names_outrank_the_catalogue_positions():
    wa, wb = _works(A, B)
    with db.tx() as c:
        c.execute("UPDATE series_memberships SET position=CASE work_id WHEN ? THEN '14' ELSE '15' END", (wa,))
    assert pairs.pair_works(PAIR, wb, "audiobook")["second"]["number"] == 15
    got = pairs.pair_works(PAIR, wb, "audiobook", names=(REAL_DIR, *REAL_FILES))
    assert (got["first"]["number"], got["second"]["number"]) == (42, 43)


def test_real_42_43_part02_splits_at_692_seconds_whatever_the_positions_are(tmp_path, listening, caplog):
    listening["segments"]["Part02.mp3"] = LIVE_PART02
    listening["silences"] = LIVE_SILENCES
    for numbers in ({"first_number": 14, "second_number": 15}, {"first_number": 42, "second_number": 43}, {}):
        with caplog.at_level("INFO"):
            first, second = pairs.plan(_files(tmp_path), A, B, **numbers)
        assert second[0].src.name == "Part02.mp3" and 696.63 < second[0].start < 698.88
        assert first[-1].end == second[0].start
    assert "numbers from the release" in caplog.text and "candidate at 692.48 s" in caplog.text
    [got] = _found(REAL_PART02, first_number=14, second_number=15)
    assert got["start"] == 692.48


def test_the_opening_of_part01_and_the_credits_of_part03_are_dropped_without_numbers():
    assert _found(PART01, first_part=True) == []
    assert _found(LIVE_PART03) == [] and _found(LIVE_PART03, first_number=14, second_number=15) == []


def test_an_announcement_repeating_the_closing_number_is_dropped():
    same = [REAL_CLOSING, _seg(690.98, 692.48, "All rights reserved."),
            _seg(692.48, 704.28, "Listening Library presents Magic Treehouse, book number forty-two.")]
    assert _found(same) == []


def test_two_different_presents_announcements_outside_the_opening_are_refused(tmp_path, listening):
    listening["segments"]["Part03.mp3"] = [_seg(1800.0, 1803.0, "All rights reserved."),
                                           _seg(1804.0, 1810.0, "Listening Library presents Magic Treehouse, book number 44.")]
    listening["segments"]["Part02.mp3"] = LIVE_PART02
    listening["silences"] = LIVE_SILENCES
    with pytest.raises(pairs.PairRefusal, match="announced 2 times"):
        pairs.plan(_files(tmp_path), A, B)


# --- #804: the cut is the first pause after the credits, not the longest one ---------------------------------
PART02_PAUSES = [(640.0, 642.5), (696.63, 698.88), (710.95, 714.54)]


def test_no_word_times_the_earliest_pause_wins_and_a_pause_after_the_announcement_is_never_chosen(monkeypatch):
    [got] = _found(LIVE_PART02, first_number=42, second_number=43)
    assert got["first_end"] == 704.28
    monkeypatch.setattr(whisper, "transcribe_words", lambda *a, **k: None)
    assert 696.63 < pairs.cut_point(got, PART02_PAUSES, Path("p.mp3")) < 698.88
    assert pairs.candidate_gaps(got, [(710.95, 714.54)]) == []
    assert pairs.cut_point(got, [(710.95, 714.54)]) is None


def test_word_times_in_the_per_segment_shape_are_read_and_give_the_same_cut(tmp_path, monkeypatch):
    _cfg(monkeypatch, llm_base_url="http://llm.test/v1", whisper_model="whisper", whisper_api_key="")
    begin = 696.63 - 5.0    # the clip starts 5 s before the first pause
    seg = {"start": 0.0, "end": 11.8, "text": "x", "words": [{"word": " Listening", "start": 698.03 - begin, "end": 698.4 - begin},
                                                              {"word": " Library", "start": 698.4 - begin, "end": 698.8 - begin}]}
    real = httpx.Client
    monkeypatch.setattr(whisper.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"segments": [seg]})), **kw))
    monkeypatch.setattr(whisper, "downmix", lambda src, dest, **k: dest.write_bytes(b"MP3"))
    [got] = _found(LIVE_PART02, first_number=42, second_number=43)
    cut = pairs.cut_point(got, PART02_PAUSES, tmp_path / "p.mp3")
    assert 696.63 < cut < 698.88
