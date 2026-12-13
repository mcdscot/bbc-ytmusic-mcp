#!/usr/bin/env python3
"""CLI entrypoint for syncing the BBC Radio 6 Music playlist to YouTube Music."""

from __future__ import annotations

import argparse
import sys
from typing import Sequence

import requests

from sixmusic import (
    BBCParseError,
    SixMusicError,
    YTMusicConfigError,
    YTMusicOAuthError,
    YTMusicSyncError,
    format_sync_summary,
    sync_sixmusic_playlist,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Create or update a private YouTube Music playlist from the current "
            "BBC Radio 6 Music A/B/C weekly playlist."
        )
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch the BBC playlist and match tracks on YouTube Music without modifying playlists.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        result = sync_sixmusic_playlist(dry_run=args.dry_run)
    except YTMusicConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1
    except YTMusicOAuthError as exc:
        print(f"YouTube Music OAuth error: {exc}", file=sys.stderr)
        return 1
    except YTMusicSyncError as exc:
        print(f"YouTube Music error: {exc}", file=sys.stderr)
        return 1
    except BBCParseError as exc:
        print(f"BBC playlist parsing error: {exc}", file=sys.stderr)
        return 1
    except requests.RequestException as exc:
        print(f"Network error while contacting BBC Radio 6 Music: {exc}", file=sys.stderr)
        return 1
    except SixMusicError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(format_sync_summary(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
