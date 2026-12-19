"""Preview or apply a subtitle-only batch."""

from pathlib import Path

from googleapiclient.errors import HttpError

from youtube3 import ChannelNotFoundException
from youtube3.cli import common
from youtube3.cli.download_options import (
    access_options, add_access_arguments, add_transfer_arguments, show_subtitle_result, transfer_options,
)
from youtube3.download import DownloadError
from youtube3.subtitle_batch import download_subtitle_batch, plan_channel_subtitles, plan_liked_subtitles


def _preview(plan):
    print(f"{plan.source}\nOutput: {plan.output}\nLanguages: {', '.join(plan.languages)}")
    if plan.auto_subtitles:
        print("Original automatic captions allowed")
    date_basis = "Publication date" if plan.channel_id else "Like date"
    print(f"{date_basis} (UTC): {plan.after or 'any start'} (inclusive) to {plan.before or 'any end'} (exclusive)")
    print(f"Transfer: {plan.transfer.description()}")
    print(f"Cookies: {'requested' if plan.access.enabled else 'none'}")
    for video_id, timestamp in zip(plan.video_ids, plan.dates, strict=True):
        print(f"{video_id} {timestamp or '(no date)'}")
    print(f"{len(plan.video_ids)} selected; {plan.unavailable} unavailable; {plan.missing_dates} missing dates")


def main():
    parser = common.parser("Preview a selection of videos and download subtitle files with --apply.")
    parser.prog = "youtube3 download subtitles"
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--likes", action="store_true", help="select current likes from the active profile")
    source.add_argument("--from", type=Path, dest="export", help="select from a saved likes export")
    source.add_argument("--channel", help="select public uploads from this channel ID or @handle")
    source.add_argument("--my-channel", action="store_true", help="select uploads from the active profile")
    parser.add_argument("--published-after", help="inclusive UTC publication date (YYYY-MM-DD)")
    parser.add_argument("--published-before", help="exclusive UTC publication date (YYYY-MM-DD)")
    parser.add_argument("--liked-after", help="inclusive UTC date of the like (YYYY-MM-DD)")
    parser.add_argument("--liked-before", help="exclusive UTC date of the like (YYYY-MM-DD)")
    parser.add_argument("--only-channel", help="only include liked videos from this channel ID")
    parser.add_argument("--subtitles", required=True, help="comma-separated exact language codes, e.g. de,en")
    parser.add_argument("--auto-subtitles", action="store_true", help="allow original automatic captions")
    parser.add_argument("--output", type=Path, default=Path("subs"), help="output folder (default: subs)")
    parser.add_argument("--report", type=Path, help="checkpoint to a new JSON file (requires --apply)")
    parser.add_argument("--continue-on-error", action="store_true", help="continue after ordinary failures; blocks stop")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="download the displayed selection")
    mode.add_argument("--dry-run", action="store_true", help="preview only (default)")
    add_transfer_arguments(parser)
    add_access_arguments(parser)
    args = parser.parse_args()
    if args.report is not None and not args.apply:
        parser.error("--report requires --apply")
    channel_source = args.channel is not None or args.my_channel
    if channel_source and any(value is not None for value in (args.liked_after, args.liked_before, args.only_channel)):
        parser.error("--liked-after, --liked-before and --only-channel require --likes or --from")
    if not channel_source and (args.published_after is not None or args.published_before is not None):
        parser.error("--published-after and --published-before require --channel or --my-channel")

    def records():
        yield from common.client(args).iterate_liked_videos()

    try:
        options = dict(output=args.output, languages=tuple(code.strip() for code in args.subtitles.split(",")),
                       auto_subtitles=args.auto_subtitles, transfer=transfer_options(args),
                       access=access_options(args, parser))
        if channel_source:
            plan = plan_channel_subtitles(
                lambda: common.client(args), channel=args.channel, my_channel=args.my_channel,
                published_after=args.published_after, published_before=args.published_before, **options,
            )
        else:
            plan = plan_liked_subtitles(
                records() if args.likes else None, export=args.export, liked_after=args.liked_after,
                liked_before=args.liked_before, only_channel=args.only_channel, **options,
            )
        _preview(plan)
        if args.apply:
            show_subtitle_result(download_subtitle_batch(plan, continue_on_error=args.continue_on_error,
                                                 report=args.report), parser)
        else:
            print("Preview only. Add --apply to check tracks and download subtitles.")
    except HttpError:
        parser.exit(1, "Error: Could not read YouTube selection.\n")
    except (ChannelNotFoundException, DownloadError, ValueError) as error:
        parser.exit(1, f"Error: {error}\n")


if __name__ == "__main__":
    main()
