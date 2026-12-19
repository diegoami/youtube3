"""Plan subtitle selection and execute it independently of the source."""

from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from hashlib import file_digest
from pathlib import Path
import re

from . import download, likes
from .channel import _channel_filter, _valid_channel_id
from .download_batch import _checkpoint, _read_report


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
    channel_id: str | None = None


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


def plan_channel_subtitles(client, *, channel=None, my_channel=False, output="subs", languages,
                           auto_subtitles=False, published_after=None, published_before=None,
                           transfer=None, access=None):
    """Freeze a subtitle selection from a channel's uploads.

    Supply a YoutubeClient or a zero-argument client factory. A factory is
    called only after local argument validation. Named channels include public
    uploads only. Date bounds apply to video publication in UTC.
    """
    if (channel is None) == (not my_channel):
        raise ValueError("Choose one channel source: ID or @handle, or the active channel")
    _channel_filter(channel)
    after, before = _bounds(published_after, published_before)
    languages = download._subtitle_languages(languages, auto_subtitles)
    output = Path(output).expanduser()
    access = access or download.AccessOptions()
    download._check_cookie_paths(access, output)
    client = client() if callable(client) else client
    channel_id, playlist_id = client.resolve_uploads(channel)
    dates = {}
    unavailable = missing_dates = 0
    for item, details in client._iterate_upload_resources(playlist_id):
        content = item["contentDetails"]
        video = content["videoId"]
        if not _valid_video_id(video):
            raise ValueError("Invalid video ID in channel uploads")
        if details is None or (not my_channel and details.get("status", {}).get("privacyStatus") != "public"):
            unavailable += 1
            continue
        published = _utc_date(content.get("videoPublishedAt"))
        if after is not None or before is not None:
            if published is None:
                missing_dates += 1
                continue
            instant = datetime.fromisoformat(published)
            if (after is not None and instant < after) or (before is not None and instant >= before):
                continue
        dates.setdefault(video, published)
    return SubtitleBatchPlan(tuple(dates), tuple(dates.values()), f"Channel uploads ({channel_id})",
                             after, before, output, languages, auto_subtitles,
                             transfer or download.TransferOptions(), access, unavailable, missing_dates, channel_id)


def download_subtitle_batch(plan, *, continue_on_error=False, report=None):
    """Apply the frozen selection, optionally checkpointing to a new report."""
    if report is not None:
        snapshot = _SubtitleReport(
            plan.output.resolve(), plan.languages, plan.auto_subtitles, plan.transfer, plan.access.enabled,
            tuple(_TrackRecord(video, language, "unattempted")
                  for video in plan.video_ids for language in plan.languages),
        )
        return _run_report(snapshot, plan.access, report, continue_on_error, retry=False)
    return SubtitleBatchResult(tuple(_video_results(
        plan.output, plan.auto_subtitles, plan.transfer, plan.access,
        dict.fromkeys(plan.video_ids, plan.languages), continue_on_error,
    )))


def _video_results(output, auto, transfer, access, groups, continue_on_error, *, incremental=False, retry=False):
    stopped = False
    for index, (video, languages) in enumerate(groups.items()):
        if stopped:
            yield from (download.SubtitleResult(video, language, "unattempted") for language in languages)
            continue
        selection = download.plan_subtitles(video, output, languages, auto_subtitles=auto,
                                            transfer=transfer, access=access)
        if index and transfer.sleep_interval:
            download.time.sleep(transfer.sleep_interval)
        if retry:
            tracks = download._subtitle_results(selection, replace_existing=set(languages))
        elif incremental:
            tracks = download._subtitle_results(selection)
        else:
            tracks = download.download_subtitles(selection)
        for track in tracks:
            stopped |= track.blocked or (track.status == "failed" and not continue_on_error)
            yield track


_COMPLETE = {"saved", "already_present"}
_PENDING = {"failed", "unattempted"}


@dataclass(frozen=True)
class _TrackRecord:
    video_id: str
    language: str
    status: str
    file: str | None = None
    sha256: str | None = None
    blocked: bool = False

    def result(self, output):
        return download.SubtitleResult(self.video_id, self.language, self.status,
                                       output / self.file if self.file else None, self.blocked)


@dataclass(frozen=True)
class _SubtitleReport:
    output: Path
    languages: tuple[str, ...]
    auto_subtitles: bool
    transfer: download.TransferOptions
    requires_cookies: bool
    entries: tuple[_TrackRecord, ...]

    def payload(self, entries):
        return {
            "kind": "subtitles",
            "schema_version": 1,
            "output": str(self.output),
            "languages": list(self.languages),
            "auto_subtitles": self.auto_subtitles,
            "transfer": asdict(self.transfer),
            "requires_cookies": self.requires_cookies,
            "video_ids": list(dict.fromkeys(entry.video_id for entry in self.entries)),
            "entries": [asdict(entry) for entry in entries],
        }


def _digest(path):
    try:
        if download._complete_subtitle(path):
            with path.open("rb") as stream:
                return file_digest(stream, "sha256").hexdigest()
    except OSError:
        pass
    return None


def _valid_name(name, video, language, allow_auto, *, ignore_case=False):
    if not isinstance(name, str):
        return False
    if ignore_case:
        name, video, language = name.casefold(), video.casefold(), language.casefold()
    auto = r"(?:\.auto)?" if allow_auto else ""
    return re.fullmatch(
        rf"{re.escape(video)}\.{re.escape(language)}{auto}\.[A-Za-z0-9]{{1,12}}", name,
    ) is not None


def _parse_report(payload):
    try:
        if (payload["kind"] != "subtitles" or type(payload["schema_version"]) is not int
                or payload["schema_version"] != 1):
            raise ValueError
        output = Path(payload["output"])
        if not output.is_absolute() or "\0" in str(output) or ".." in output.parts:
            raise ValueError
        auto, cookies = payload["auto_subtitles"], payload["requires_cookies"]
        if type(cookies) is not bool or not isinstance(payload["languages"], list):
            raise ValueError
        languages = download._subtitle_languages(payload["languages"], auto)
        if list(languages) != payload["languages"]:
            raise ValueError
        transfer = download.TransferOptions(**payload["transfer"])
        video_ids = payload["video_ids"]
        if (not isinstance(video_ids, list) or not all(map(_valid_video_id, video_ids))
                or len(set(video_ids)) != len(video_ids) or not isinstance(payload["entries"], list)):
            raise ValueError
        entries = []
        expected = ((video, language) for video in video_ids for language in languages)
        for data, (video, language) in zip(payload["entries"], expected, strict=True):
            entry = _TrackRecord(**data)
            if ((entry.video_id, entry.language) != (video, language)
                    or entry.status not in _COMPLETE | _PENDING | {"missing", "unavailable"}
                    or type(entry.blocked) is not bool):
                raise ValueError
            if entry.status in _COMPLETE:
                if (not _valid_name(entry.file, video, language, auto) or not isinstance(entry.sha256, str)
                        or not re.fullmatch(r"[a-f0-9]{64}", entry.sha256)):
                    raise ValueError
            elif entry.file is not None or entry.sha256 is not None:
                raise ValueError
            entries.append(entry)
    except (KeyError, TypeError, ValueError):
        raise download.DownloadError("Invalid subtitle download report") from None
    return _SubtitleReport(output, languages, auto, transfer, cookies, tuple(entries))


@dataclass(frozen=True)
class SubtitleRetryPlan:
    """A fixed subtitle report and transient retry access options."""

    _snapshot: _SubtitleReport
    access: download.AccessOptions

    @property
    def output(self):
        return self._snapshot.output

    @property
    def transfer(self):
        return self._snapshot.transfer

    @property
    def requires_cookies(self):
        return self._snapshot.requires_cookies

    @property
    def pending(self):
        return tuple((entry.video_id, entry.language) for entry in self._snapshot.entries
                     if _needs_retry(entry, self.output))

    def apply(self, *, report=None, continue_on_error=False):
        """Recheck completed outputs and apply the remaining pairs."""
        return _run_report(self._snapshot, self.access, report, continue_on_error, retry=True)


def plan_subtitle_retry(report, *, access=None, sleep_interval=None):
    """Load a frozen subtitle selection without its source or downloader."""
    return _subtitle_retry_plan(_read_report(report), access, sleep_interval)


def _subtitle_retry_plan(payload, access=None, sleep_interval=None):
    snapshot = _parse_report(payload)
    if sleep_interval is not None:
        snapshot = replace(snapshot, transfer=replace(snapshot.transfer, sleep_interval=sleep_interval))
    return SubtitleRetryPlan(snapshot, access or download.AccessOptions())


def _needs_retry(entry, output):
    return entry.status in _PENDING or (entry.status in _COMPLETE and _digest(output / entry.file) != entry.sha256)


def _record_result(result, snapshot):
    video, language, status = result.video_id, result.language, result.status
    if status in _COMPLETE:
        path = result.path
        digest = _digest(path) if path is not None else None
        if digest is not None and _valid_name(path.name, video, language, snapshot.auto_subtitles):
            return _TrackRecord(video, language, status, path.name, digest, result.blocked)
        status = "failed"
    return _TrackRecord(video, language, status, blocked=result.blocked)


def _run_report(snapshot, access, report, continue_on_error, *, retry):
    snapshot = replace(snapshot, requires_cookies=snapshot.requires_cookies or access.enabled)
    entries = list(snapshot.entries)
    groups = {}
    positions = {}
    for index, entry in enumerate(entries):
        if _needs_retry(entry, snapshot.output):
            positions[(entry.video_id, entry.language)] = index
            groups.setdefault(entry.video_id, []).append(entry.language)
            entries[index] = _TrackRecord(entry.video_id, entry.language, "unattempted")
        elif retry and entry.blocked:
            entries[index] = replace(entry, blocked=False)
    if groups and snapshot.requires_cookies and not access.enabled:
        raise download.DownloadError("Re-supply a cookie option to apply this subtitle report")
    path = Path(report).expanduser() if report is not None else None
    download._check_cookie_paths(access, snapshot.output, path)
    if path is not None:
        resolved = path.resolve()
        output = snapshot.output.resolve()
        if resolved == output or (resolved.parent == output and any(
            _valid_name(resolved.name, entry.video_id, entry.language, allow_auto=True, ignore_case=True)
            for entry in entries
        )):
            raise download.DownloadError("Subtitle report must differ from output directory and track paths")
        _checkpoint(path, snapshot.payload(entries), create=True)
    for result in _video_results(snapshot.output, snapshot.auto_subtitles, snapshot.transfer, access,
                                 groups, continue_on_error, incremental=True, retry=retry):
        if result.status == "unattempted":
            continue
        index = positions[(result.video_id, result.language)]
        entries[index] = _record_result(result, snapshot)
        if path is not None:
            _checkpoint(path, snapshot.payload(entries))
    return SubtitleBatchResult(tuple(entry.result(snapshot.output) for entry in entries))
