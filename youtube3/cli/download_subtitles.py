"""Preview or apply a subtitle-only batch."""

from pathlib import Path

from googleapiclient.errors import HttpError

from youtube3.cli import common
from youtube3.cli.download_options import access_options, add_access_arguments, add_transfer_arguments, transfer_options
from youtube3.download import DownloadError
from youtube3.subtitle_batch import download_subtitle_batch, plan_liked_subtitles


def _preview(plan):
    print(f"{plan.source}\nOutput: {plan.output}\nLanguages: {', '.join(plan.languages)}")
    if plan.auto_subtitles:
        print("Original automatic captions allowed")
    print(f"UTC range: {plan.after or 'any start'} (inclusive) to {plan.before or 'any end'} (exclusive)")
    print(f"Transfer: {plan.transfer.description()}")
    print(f"Cookies: {'requested' if plan.access.enabled else 'none'}")
    for video_id, timestamp in zip(plan.video_ids, plan.dates, strict=True):
        print(f"{video_id} {timestamp or '(no date)'}")
    print(f"{len(plan.video_ids)} selected; {plan.unavailable} unavailable; {plan.missing_dates} missing dates")


def _show_result(result, parser):
    for entry in result.entries:
        print(f"{entry.video_id} {entry.language}: {entry.status.replace('_', ' ')}"
              + (f" ({entry.path})" if entry.path else "")
              + (" (rate limit or bot challenge)" if entry.blocked else ""))
    print(result.summary())
    if result.failed:
        parser.exit(1, "Some subtitle transfers failed.\n")


def main():
    parser = common.parser("Preview a selection of videos and download subtitle files with --apply.")
    parser.prog = "youtube3 download subtitles"
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--likes", action="store_true", help="select current likes from the active profile")
    source.add_argument("--from", type=Path, dest="export", help="select from a saved likes export")
    parser.add_argument("--liked-after", help="inclusive UTC date of the like (YYYY-MM-DD)")
    parser.add_argument("--liked-before", help="exclusive UTC date of the like (YYYY-MM-DD)")
    parser.add_argument("--only-channel", help="only include liked videos from this channel ID")
    parser.add_argument("--subtitles", required=True, help="comma-separated exact language codes, e.g. de,en")
    parser.add_argument("--auto-subtitles", action="store_true", help="allow original automatic captions")
    parser.add_argument("--output", type=Path, default=Path("subs"), help="output folder (default: subs)")
    parser.add_argument("--continue-on-error", action="store_true", help="continue after ordinary failures; blocks stop")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="download the displayed selection")
    mode.add_argument("--dry-run", action="store_true", help="preview only (default)")
    add_transfer_arguments(parser)
    add_access_arguments(parser)
    args = parser.parse_args()

    def records():
        yield from common.client(args).iterate_liked_videos()

    try:
        plan = plan_liked_subtitles(
            records() if args.likes else None, export=args.export, output=args.output,
            languages=tuple(language.strip() for language in args.subtitles.split(",")),
            auto_subtitles=args.auto_subtitles, liked_after=args.liked_after, liked_before=args.liked_before,
            only_channel=args.only_channel, transfer=transfer_options(args), access=access_options(args, parser),
        )
        _preview(plan)
        if args.apply:
            _show_result(download_subtitle_batch(plan, continue_on_error=args.continue_on_error), parser)
        else:
            print("Preview only. Add --apply to check tracks and download subtitles.")
    except HttpError:
        parser.exit(1, "Error: Could not read YouTube selection.\n")
    except (DownloadError, ValueError) as error:
        parser.exit(1, f"Error: {error}\n")


if __name__ == "__main__":
    main()
