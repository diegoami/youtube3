import sys

import pytest

from youtube3.cli import main


VTT = """WEBVTT
Kind: captions
Language: uk

NOTE Ignore this comment

00:00.000 --> 00:01.000 align:start
<c>Привіт</c>

next
00:01.000 --> 00:02.000
Привіт
<00:01.200><c>Світ &amp; Україна</c>

00:03.000 --> 00:04.000
Привіт
"""

SRT = """1
00:00:00,000 --> 00:00:01,000
<i>Привіт</i>
"""


@pytest.mark.parametrize(("extension", "source", "expected"), [
    ("vtt", VTT, "Привіт\nСвіт & Україна\nПривіт\n"),
    ("srt", SRT, "Привіт\n"),
])
def test_convert_subtitle_file(monkeypatch, tmp_path, extension, source, expected):
    track = tmp_path / f"track.{extension}"
    if extension == "vtt":
        source = source.replace("<c>Привіт", " \n<c>Привіт")
        source += "\n00:04.000 --> 00:05.000\n \n"
    track.write_bytes(source.encode("utf-8-sig"))
    monkeypatch.setattr(sys, "argv", ["youtube3", "download", "subtitle-text", str(track)])
    main.main()
    assert track.with_suffix(".txt").read_text(encoding="utf-8") == expected


def test_existing_text_file_is_preserved(monkeypatch, tmp_path, capsys):
    track = tmp_path / "track.vtt"
    track.write_text(VTT, encoding="utf-8")
    output = tmp_path / "notes.txt"
    output.write_text("original", encoding="utf-8")
    monkeypatch.setattr(sys, "argv",
                        ["youtube3", "download", "subtitle-text", str(track), "--out", str(output)])
    with pytest.raises(SystemExit) as exc:
        main.main()
    assert exc.value.code == 1
    assert "already exists" in capsys.readouterr().err
    assert output.read_text(encoding="utf-8") == "original"
