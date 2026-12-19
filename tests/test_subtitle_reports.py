import json
import sys
from pathlib import Path

import pytest

from youtube3 import download
from youtube3.cli import common, main
from youtube3.subtitle_batch import download_subtitle_batch, plan_liked_subtitles, plan_subtitle_retry


VIDEO = "BaW_jenozKc"
OTHER = "abcdefghijk"


def plan(tmp_path, *, cookies=None):
    records = [{"video_id": video, "available": True} for video in (VIDEO, OTHER)]
    return plan_liked_subtitles(records, output=tmp_path / "subs", languages=["de", "en"],
                                access=download.AccessOptions(cookies=cookies))


def save(selection, language):
    path = selection.output / f"{selection.video_id}.{language}.vtt"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"WEBVTT\n\n")
    return download.SubtitleResult(selection.video_id, language, "saved", path)


def test_checkpoint_interruption_and_repair(monkeypatch, tmp_path):
    report = tmp_path / "run.json"
    initial = plan(tmp_path)

    def interrupted(selection, **kwargs):
        yield save(selection, "de")
        raise KeyboardInterrupt

    monkeypatch.setattr(download, "_subtitle_results", interrupted)
    with pytest.raises(KeyboardInterrupt):
        download_subtitle_batch(initial, report=report)
    assert plan_subtitle_retry(report).pending == ((VIDEO, "en"), (OTHER, "de"), (OTHER, "en"))
    path = initial.output / f"{VIDEO}.de.vtt"
    path.write_bytes(b"damage")
    assert plan_subtitle_retry(report).pending[0] == (VIDEO, "de")
    path.unlink()
    assert plan_subtitle_retry(report).pending[0] == (VIDEO, "de")
    path.with_suffix(".vtt.part").write_bytes(b"private partial")

    calls = []

    def tracks(selection, *, replace_existing):
        calls.append((selection.video_id, selection.languages, replace_existing))
        return (save(selection, language) for language in selection.languages)

    monkeypatch.setattr(download, "_subtitle_results", tracks)
    monkeypatch.setattr(common, "client", lambda *args: pytest.fail("looked up source again"))
    output = tmp_path / "retry.json"
    monkeypatch.setattr(sys, "argv", ["youtube3", "download", "retry", str(report), "--apply",
                                     "--report", str(output)])
    main.main()
    assert [(video, languages) for video, languages, _ in calls] == [
        (VIDEO, ("de", "en")), (OTHER, ("de", "en")),
    ]
    assert all(forced == set(languages) for _, languages, forced in calls)
    assert path.read_bytes() == b"WEBVTT\n\n"
    assert not plan_subtitle_retry(output).pending


def test_block_and_cookie_requirement_without_source_details(monkeypatch, tmp_path):
    report = tmp_path / "run.json"
    secret = tmp_path / "synthetic-cookie-secret"
    initial = plan(tmp_path, cookies=secret)
    calls = []

    def blocked(selection, **kwargs):
        calls.append(selection.video_id)
        yield save(selection, "de")
        yield download.SubtitleResult(selection.video_id, "en", "failed", blocked=True)

    monkeypatch.setattr(download, "_subtitle_results", blocked)
    result = download_subtitle_batch(initial, report=report, continue_on_error=True)
    assert result.failed == 1
    assert calls == [VIDEO]
    assert plan_subtitle_retry(report).pending == ((VIDEO, "en"), (OTHER, "de"), (OTHER, "en"))
    assert str(secret) not in report.read_text(encoding="utf-8")
    monkeypatch.setattr(download, "_subtitle_results", lambda *args: pytest.fail("transferred tracks"))
    with pytest.raises(download.DownloadError, match="cookie"):
        plan_subtitle_retry(report).apply()
    with pytest.raises(download.DownloadError, match="report"):
        download_subtitle_batch(initial, report=report)


    def resume(selection, **kwargs):
        calls.append((selection.video_id, selection.languages))
        assert selection.access.cookies == secret
        return (save(selection, language) for language in selection.languages)

    monkeypatch.setattr(download, "_subtitle_results", resume)
    retry = plan_subtitle_retry(report, access=download.AccessOptions(cookies=secret))
    assert not retry.apply().failed
    assert calls == [VIDEO, (VIDEO, ("en",)), (OTHER, ("de", "en"))]


def test_retry_validates_manifest_and_preserves_terminal_siblings(monkeypatch, tmp_path):
    report = tmp_path / "run.json"

    def tracks(selection, **kwargs):
        if selection.video_id == VIDEO:
            yield download.SubtitleResult(VIDEO, "de", "unavailable")
            yield download.SubtitleResult(VIDEO, "en", "missing")
        else:
            yield download.SubtitleResult(OTHER, "de", "failed")
            yield save(selection, "en")

    monkeypatch.setattr(download, "_subtitle_results", tracks)
    download_subtitle_batch(plan(tmp_path), report=report)
    assert plan_subtitle_retry(report).pending == ((OTHER, "de"),)
    payload = json.loads(report.read_text(encoding="utf-8"))
    payload["entries"][-1]["file"] = str(Path("..") / "synthetic-cookie-secret")
    report.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(download.DownloadError, match="Invalid subtitle"):
        plan_subtitle_retry(report)


def test_backend_error_details_are_excluded(monkeypatch, tmp_path):
    from types import SimpleNamespace

    class Backend:
        def __init__(self, _options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def extract_info(self, *args, **kwargs):
            raise RuntimeError("HTTP Error 429: https://example.test/timedtext?secret=synthetic")

    monkeypatch.setattr(download, "_backend", lambda: SimpleNamespace(
        YoutubeDL=Backend, utils=SimpleNamespace(DownloadError=RuntimeError)))
    monkeypatch.setattr(download, "_runtime_options", lambda **kwargs: {})
    report = tmp_path / "run.json"
    assert download_subtitle_batch(plan(tmp_path), report=report, continue_on_error=True).failed
    assert "synthetic" not in report.read_text(encoding="utf-8")
    assert len(plan_subtitle_retry(report).pending) == 4


def test_retry_report_cannot_overwrite_track_through_output_alias(monkeypatch, tmp_path):
    source = tmp_path / "run.json"
    initial = plan(tmp_path)

    def tracks(selection, **kwargs):
        return (save(selection, language) for language in selection.languages)

    monkeypatch.setattr(download, "_subtitle_results", tracks)
    download_subtitle_batch(initial, report=source)
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(initial.output, target_is_directory=True)
    except OSError as error:
        if getattr(error, "winerror", None) == 1314:
            pytest.skip("Directory symlinks require additional privileges on Windows")
        raise
    payload = json.loads(source.read_text(encoding="utf-8"))
    payload["output"] = str(alias)
    source.write_text(json.dumps(payload), encoding="utf-8")
    track = initial.output / f"{VIDEO}.de.vtt"
    track.unlink()

    with pytest.raises(download.DownloadError, match="must differ from output directory and track paths"):
        plan_subtitle_retry(source).apply(report=track)
    assert not track.exists()


@pytest.mark.parametrize("filename", ["BAW_JENOZKC.DE.VTT", "BAW_JENOZKC.DE.AUTO.VTT"])
def test_report_guard_matches_pending_track_regardless_of_case(monkeypatch, tmp_path, filename):
    initial = plan(tmp_path)
    target = initial.output / filename
    monkeypatch.setattr(download, "_subtitle_results", lambda selection, **kwargs: (
        download.SubtitleResult(selection.video_id, language, "missing") for language in selection.languages
    ))
    with pytest.raises(download.DownloadError, match="must differ from output directory and track paths"):
        download_subtitle_batch(initial, report=target)
    assert not target.exists()
