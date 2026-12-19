import json
import sys

import pytest

from youtube3 import download
from youtube3.cli import common, main
from youtube3.subtitle_batch import plan_liked_subtitles


START = "BaW_jenozKc"
END = "abcdefghijk"
CHANNEL = "UC" + "a" * 22


def records():
    boundary = {"video_id": START, "liked_at": "2026-10-01T00:00:00Z",
                "published_at": "2020-01-01T00:00:00Z", "available": True, "channel_id": CHANNEL}
    return [
        boundary,
        dict(boundary, video_id=END, liked_at="2026-11-01T00:00:00Z"),
        dict(boundary, video_id="aaaaaaaaaaa", channel_id="UC" + "b" * 22, channel_title=CHANNEL),
        boundary,
        dict(boundary, video_id="bbbbbbbbbbb", liked_at=None),
        dict(boundary, video_id="ccccccccccc", available=False),
    ]


def export(tmp_path):
    source = tmp_path / "synthetic.json"
    source.write_text(json.dumps({"videos": records()}), encoding="utf-8")
    return source


def cli(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["youtube3", "download", "subtitles", *map(str, args)])
    main.main()


def test_equivalent_export_and_current_likes(tmp_path):
    def paginated():
        for page in (records()[:2], records()[2:]):
            yield from page

    settings = dict(output=tmp_path / "subs", languages=["de"], liked_after="2026-10-01",
                    liked_before="2026-11-01", only_channel=CHANNEL)
    account = plan_liked_subtitles(paginated(), **settings)
    saved = plan_liked_subtitles(export=export(tmp_path), **settings)
    assert account.video_ids == saved.video_ids == (START,)
    assert (account.unavailable, account.missing_dates) == (1, 1)
    assert plan_liked_subtitles([], **settings).video_ids == ()


def test_cli_export_preview_has_no_account_backend_or_output(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(common, "client", lambda *args: pytest.fail("OAuth accessed"))
    monkeypatch.setattr(download, "_backend", lambda: pytest.fail("yt-dlp accessed"))
    dest = tmp_path / "subs"
    cli(monkeypatch, "--from", export(tmp_path), "--subtitles", "de", "--output", dest,
        "--liked-after", "2026-10-01", "--liked-before", "2026-11-01", "--only-channel", CHANNEL,
        "--cookies", tmp_path / "nonexistent")
    out = capsys.readouterr().out
    assert START in out and END not in out
    assert "1 unavailable" in out and "1 missing date" in out
    assert not dest.exists()


def test_invalid_range_precedes_account_access(monkeypatch, capsys):
    monkeypatch.setattr(common, "client", lambda *args: pytest.fail("OAuth accessed"))
    with pytest.raises(SystemExit) as exc:
        cli(monkeypatch, "--likes", "--subtitles", "de",
            "--liked-after", "2026-10-01", "--liked-before", "2026-10-01")
    assert exc.value.code == 1
    assert "before" in capsys.readouterr().err


def test_cli_apply_only_transfers_selected_ids_and_shows_partial_success(monkeypatch, tmp_path, capsys):
    calls = []

    class Client:
        def iterate_liked_videos(self):
            yield from records()[:2]
            yield from records()[2:]

    def results(plan):
        calls.append(plan.video_id)
        yield download.SubtitleResult(plan.video_id, "de", "saved")
        yield download.SubtitleResult(plan.video_id, "en", "failed")

    monkeypatch.setattr(common, "client", lambda args: Client() if args.profile == "test" else pytest.fail("profile"))
    monkeypatch.setattr(download, "_subtitle_results", results)
    with pytest.raises(SystemExit) as exc:
        cli(monkeypatch, "--likes", "--profile", "test", "--subtitles", "de,en", "--apply",
            "--liked-after", "2026-10-01", "--liked-before", "2026-11-01", "--only-channel", CHANNEL,
            "--output", tmp_path)
    assert exc.value.code == 1
    assert calls == [START]
    output = capsys.readouterr().out
    assert "de: saved" in output and "en: failed" in output


def test_batch_stops_on_block_even_with_continue(monkeypatch, tmp_path):
    from youtube3.subtitle_batch import download_subtitle_batch

    plan = plan_liked_subtitles(records()[:3], languages=["de"], output=tmp_path,
                                transfer=download.TransferOptions(sleep_interval=2))
    events = []

    def execute(video):
        events.append(video.video_id)
        return (download.SubtitleResult(video.video_id, "de", "failed", blocked=video.video_id == END),)

    monkeypatch.setattr(download, "download_subtitles", execute)
    monkeypatch.setattr(download.time, "sleep", events.append)
    result = download_subtitle_batch(plan, continue_on_error=True)
    assert events == [START, 2, END]
    assert [entry.status for entry in result.entries] == ["failed", "failed", "unattempted"]
