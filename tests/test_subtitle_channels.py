import sys

import pytest

from youtube3 import ChannelNotFoundException, download
from youtube3.cli import common, main
from youtube3.subtitle_batch import plan_channel_subtitles, plan_liked_subtitles


CHANNEL = "UC" + "a" * 22
START = "BaW_jenozKc"
END = "abcdefghijk"
OLD = "ccccccccccc"
UNDATED = "ddddddddddd"
UNLISTED = "eeeeeeeeeee"
PRIVATE = "fffffffffff"
DELETED = "ggggggggggg"


def lookup():
    return {"items": [{"id": CHANNEL, "contentDetails": {"relatedPlaylists": {"uploads": "UU-example"}}}]}


def item(video, published=None):
    info = {"videoId": video}
    if published is not None:
        info["videoPublishedAt"] = published
    return {"contentDetails": info, "snippet": {"publishedAt": "2026-10-15T00:00:00Z"}}


def videos(*pairs):
    return {"items": [{"id": video, "status": {"privacyStatus": privacy},
                       "snippet": {"publishedAt": "2026-10-15T00:00:00Z"}}
                      for video, privacy in pairs]}


def account(fake):
    return fake(
        lookup(),
        {"items": [item(START, "2026-10-01T02:00:00+02:00"), item(OLD, "2020-01-01T00:00:00Z"),
                   item(UNLISTED, "2026-10-02T00:00:00Z")], "nextPageToken": "NEXT"},
        videos((START, "public"), (OLD, "public"), (UNLISTED, "unlisted")),
        {"items": [item(END, "2026-11-01T00:00:00Z"), item(UNDATED),
                   item(PRIVATE, "2026-10-15T00:00:00Z"), item(DELETED)]},
        videos((END, "public"), (UNDATED, "public"), (PRIVATE, "private")),
    )


@pytest.mark.parametrize(("channel", "mine", "filter_key", "filter_value", "expected"), [
    (CHANNEL, False, "id", CHANNEL, (START,)),
    ("@example", False, "forHandle", "@example", (START,)),
    (None, True, "mine", "true", (START, UNLISTED, PRIVATE)),
])
def test_channel_sources_paginate_and_use_video_publication(
    fake, channel, mine, filter_key, filter_value, expected,
):
    yt = account(fake)
    plan = plan_channel_subtitles(yt.client, channel=channel, my_channel=mine, languages=["de"],
                                  published_after="2026-10-01", published_before="2026-11-01")
    assert plan.channel_id == CHANNEL
    assert plan.video_ids == expected
    assert plan.missing_dates == 1
    assert plan.unavailable == (1 if mine else 3)
    assert [request.path for request in yt.requests] == ["channels", "playlistItems", "videos", "playlistItems", "videos"]
    assert yt.requests[0].params[filter_key] == filter_value
    assert yt.requests[1].params["playlistId"] == "UU-example"
    assert yt.requests[3].params["pageToken"] == "NEXT"
    liked = [{"video_id": OLD, "available": True, "liked_at": "2026-10-05T00:00:00Z",
              "published_at": "2020-01-01T00:00:00Z", "channel_id": CHANNEL}]
    assert plan_liked_subtitles(liked, languages=["de"], only_channel=CHANNEL,
                                liked_after="2026-10-01", liked_before="2026-11-01").video_ids == (OLD,)


def test_unknown_channel_stops_after_resolution(fake):
    yt = fake({"items": []})
    with pytest.raises(ChannelNotFoundException):
        plan_channel_subtitles(yt.client, channel="@unknown", languages=["de"])
    assert [request.path for request in yt.requests] == ["channels"]


def cli(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["youtube3", "download", "subtitles", "--subtitles", "de", *map(str, args)])
    main.main()


@pytest.mark.parametrize("malformed", [{}, {"contentDetails": {}}, {"contentDetails": {"videoId": None}}])
def test_malformed_upload_item_exits_cleanly(monkeypatch, fake, capsys, malformed):
    yt = fake(lookup(), {"items": [malformed]})
    monkeypatch.setattr(common, "client", lambda args: yt.client)
    with pytest.raises(SystemExit) as exc:
        cli(monkeypatch, "--channel", "@example", "--dry-run")
    assert exc.value.code == 1
    assert capsys.readouterr().err == "Error: Invalid video ID in channel uploads\n"
    assert [request.path for request in yt.requests] == ["channels", "playlistItems"]


@pytest.mark.parametrize("args", [
    ("--channel", "@example", "--likes"),
    ("--channel", "@example", "--liked-after", "2026-10-01"),
    ("--my-channel", "--only-channel", CHANNEL),
    ("--likes", "--published-before", "2026-11-01"),
    ("--from", "does-not-exist", "--published-before", "2026-11-01"),
    ("--my-channel", "--published-after", "2026-11-01", "--published-before", "2026-10-01"),
    ("--channel", "https://example.test/channel"),
])
def test_conflicting_or_invalid_source_options_precede_network(monkeypatch, args):
    monkeypatch.setattr(common, "client", lambda *args: pytest.fail("OAuth accessed"))
    with pytest.raises(SystemExit) as exc:
        cli(monkeypatch, *args)
    assert exc.value.code in {1, 2}


def test_channel_cli_apply_and_retry_never_reload_selection(monkeypatch, fake, tmp_path, capsys):
    yt = account(fake)
    calls = []

    def tracks(plan, **kwargs):
        calls.append(plan.video_id)
        yield download.SubtitleResult(plan.video_id, "de", "failed" if len(calls) == 1 else "missing")

    def get_client(args):
        assert args.profile == "test"
        return yt.client

    monkeypatch.setattr(common, "client", get_client)
    monkeypatch.setattr(download, "_subtitle_results", tracks)
    report = tmp_path / "channel-run.json"
    with pytest.raises(SystemExit) as exc:
        cli(monkeypatch, "--channel", "@example", "--profile", "test", "--published-after", "2026-10-01",
            "--published-before", "2026-11-01", "--output", tmp_path, "--apply", "--report", report)
    assert exc.value.code == 1
    preview = capsys.readouterr().out
    assert CHANNEL in preview and "1 selected" in preview and "Publication date" in preview
    monkeypatch.setattr(common, "client", lambda *args: pytest.fail("reloaded channel"))
    monkeypatch.setattr(sys, "argv", ["youtube3", "download", "retry", str(report), "--apply"])
    main.main()
    assert calls == [START, START]
    assert len(yt.requests) == 5
