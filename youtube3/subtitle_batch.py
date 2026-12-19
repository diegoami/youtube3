"""Plan subtitle selection and execute it independently of the source."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import re

from . import download, likes


@dataclass(frozen=True)
class SubtitleBatchPlan:
    video_ids: tuple[str, ...]
    dates: tuple[str | None, ...]
    source: str
    after: datetime | None
    before: datetime | None
    output: Path
    languages: tuple[str, ...]
    auto_subtitles: bool
    transfer: download.TransferOptions
    access: download.AccessOptions
    unavailable: int = 0
    missing_dates: int = 0


@dataclass(frozen=True)
class SubtitleBatchResult:
    entries: tuple[download.SubtitleResult, ...]

    @property
    def failed(self):
        return sum(entry.status == "failed" or entry.blocked for entry in self.entries)

    def summary(self):
        counts = Counter(entry.status for entry in self.entries)
        return "; ".join(f"{counts[status]} {status.replace('_', ' ')}" for status in (
            "saved", "already_present", "missing", "unavailable", "failed", "unattempted",
        ))


def _bounds(after, before):
    try:
        start, end = (likes._day_start(value).astimezone(timezone.utc) if value is not None else None
                      for value in (after, before))
    except (ValueError, TypeError, AttributeError, OverflowError):
        raise ValueError("Expected date bounds in YYYY-MM-DD or Python date/datetime values") from None
    if start is not None and end is not None and start >= end:
        raise ValueError("The after bound must be before the before bound")
    return start, end


def _valid_video_id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{11}", value) is not None


def _valid_channel_id(value):
    return isinstance(value, str) and re.fullmatch(r"UC[A-Za-z0-9_-]{22}", value) is not None


def _utc_date(value):
    if value is None or value == "":
        return None
    try:
        value = datetime.fromisoformat(value)
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError, OverflowError):
        raise ValueError("Invalid subtitle source timestamp") from None


def _select_likes(videos, after, before, only_channel):
    available = []
    unavailable = missing_dates = 0
    for record in videos:
        if (not isinstance(record, dict) or not _valid_video_id(record.get("video_id"))
                or type(record.get("available")) is not bool):
            raise ValueError("Invalid likes record: expected a video ID and availability")
        if not record["available"]:
            unavailable += 1
            continue
        if only_channel is not None and record.get("channel_id") != only_channel:
            continue
        liked_at = _utc_date(record.get("liked_at"))
        if liked_at is None and (after is not None or before is not None):
            missing_dates += 1
        available.append({"video_id": record["video_id"], "liked_at": liked_at})
    selected = likes.select(available, liked_after=after, liked_before=before)
    dates = {}
    for record in selected:
        dates.setdefault(record["video_id"], record["liked_at"])
    return dates, unavailable, missing_dates


def plan_liked_subtitles(videos=None, *, export=None, output="subs", languages, auto_subtitles=False,
                         liked_after=None, liked_before=None, only_channel=None, transfer=None, access=None):
    """Freeze a subtitle selection from liked records or a saved likes export.

    Pass client.iterate_liked_videos() for the active account. The iterable is
    consumed once after validating the selection options. Date bounds apply to
    like timestamps, with an inclusive start and exclusive end in UTC.
    """
    if (videos is None) == (export is None):
        raise ValueError("Choose one likes source: account records or an export")
    after, before = _bounds(liked_after, liked_before)
    if only_channel is not None and not _valid_channel_id(only_channel):
        raise ValueError("Expected a channel ID for only-channel")
    languages = download._subtitle_languages(languages, auto_subtitles)
    output = Path(output).expanduser()
    access = access or download.AccessOptions()
    download._check_cookie_paths(access, output, export)
    source = "Current likes"
    if export is not None:
        source = "Likes export"
        try:
            videos = likes.load_export(Path(export).expanduser())["videos"]
        except (OSError, UnicodeError, ValueError, KeyError, TypeError):
            raise ValueError("Cannot load a valid likes export") from None
        if not isinstance(videos, list):
            raise ValueError("Likes export must contain an array of videos")
    dates, unavailable, missing_dates = _select_likes(videos, after, before, only_channel)
    return SubtitleBatchPlan(tuple(dates), tuple(dates.values()), source, after, before, output, languages,
                             auto_subtitles, transfer or download.TransferOptions(), access,
                             unavailable, missing_dates)


def download_subtitle_batch(plan, *, continue_on_error=False):
    """Apply the frozen selection, pacing separate video extractions."""
    entries = []
    stopped = False
    for index, video in enumerate(plan.video_ids):
        if stopped:
            entries.extend(download.SubtitleResult(video, language, "unattempted")
                           for language in plan.languages)
            continue
        selection = download.plan_subtitles(video, plan.output, plan.languages, auto_subtitles=plan.auto_subtitles,
                                            transfer=plan.transfer, access=plan.access)
        if index and plan.transfer.sleep_interval:
            download.time.sleep(plan.transfer.sleep_interval)
        results = download.download_subtitles(selection)
        entries.extend(results)
        stopped = any(entry.blocked or (entry.status == "failed" and not continue_on_error) for entry in results)
    return SubtitleBatchResult(tuple(entries))
