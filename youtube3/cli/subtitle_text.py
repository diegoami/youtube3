"""Convert a saved subtitle file to local plain text."""

import argparse
from pathlib import Path

from youtube3.captions import caption_text


def main():
    parser = argparse.ArgumentParser(
        prog="youtube3 download subtitle-text",
        description="Convert a local WebVTT or SRT subtitle file to plain UTF-8 text.",
    )
    parser.add_argument("track", type=Path, help="saved .vtt or .srt subtitle")
    parser.add_argument("--out", type=Path, help="new text file (default: replace the source extension with .txt)")
    args = parser.parse_args()
    track = args.track.expanduser()
    try:
        output = args.out.expanduser() if args.out else track.with_suffix(".txt")
        text = caption_text(track)
        with output.open("x", encoding="utf-8", newline="\n") as destination:
            destination.write(text)
    except FileExistsError:
        parser.exit(1, "Error: Text output already exists. Choose a new --out path.\n")
    except (OSError, ValueError) as error:
        parser.exit(1, f"Error: {error}\n")
    print(f"Saved {output}")


if __name__ == "__main__":
    main()
