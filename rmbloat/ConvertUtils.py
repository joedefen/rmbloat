#!/usr/bin/env python3
"""Utility functions for video file conversion
"""
import os
import re
import shlex
import sys

from .VideoParser import VideoParser

VIDEO_EXTENSIONS = {
    '.mp4', '.mov', '.mkv', '.mk3d', '.avi', '.divx', '.webm', '.mxf',
    '.wmv', '.asf', '.mpg', '.mpeg', '.ps', '.m2p', '.m1v', '.m2v',
    '.3gp', '.m4v', '.ts', '.mts', '.m2ts', '.vob', '.ogv',
    '.flv', '.qt', '.rm', '.rmvb'
}

# Filename prefixes to skip during processing (treated as non-video files).
# `.rmbloat-` covers private work files and rollback names created by a failed swap,
# which must never be rescanned or re-encoded.
SKIP_PREFIXES = ('TEMP.', 'ORIG.', 'SAMPLE.', '.rmbloat-')

# Directory names that hold deleted files, snapshots, or filesystem metadata.
# Their contents must never be probed or converted: media found there
# is either awaiting permanent removal or is system/thumbnail data.
# Names are compared case-insensitively (`@eaDir` vs `@EADIR`).
EXCLUDED_DIR_NAMES = frozenset({
    'trash',                     # generic trash; Linux/Btrfs per-user trash
    '.trashes',                  # macOS per-volume trash
    '.recycle',                  # Android/SMB .recycle stores
    '#recycle',                  # Synology recycle bin
    '#snapshot',                 # Synology snapshot store
    '@recycle',                  # QNAP recycle bin
    '@recently-snapshot',        # QNAP snapshot store
    '@eadir',                    # Synology metadata/thumbnail cache
    '.@__thumb',                 # QNAP thumbnail cache
    '$recycle.bin',              # Windows recycle bin
    'recycler',                  # legacy Windows recycle bin
    'system volume information',  # Windows NTFS metadata
    '.snapshot',                 # generic/Btrfs snapshot store
    'lost+found',                # ext2/3/4 recovery directory
})

# Directory name prefixes to skip.  Covers macOS `.Trash`,
# the per-user `.Trash-1000` directories created on non-Home mounts,
# and rmbloat's own private per-job work directories.
EXCLUDED_DIR_PREFIXES = ('.trash', '.rmbloat-')


def is_excluded_directory(dir_name: str) -> bool:
    """Return True when *dir_name* is a trash/recycle/snapshot/system
    directory whose contents must not be traversed by rmbloat.

    Comparison is case-insensitive so that `@Recycle` (QNAP) and `$RECYCLE.BIN`
    (Windows) are matched regardless of how the share exposes their case.
    """
    name = dir_name.lower()
    return name in EXCLUDED_DIR_NAMES or name.startswith(EXCLUDED_DIR_PREFIXES)


def bash_quote(args):
    """Converts a Python list of arguments into a single, properly quoted Bash command string.
    """
    quoted_args = []
    for arg in args:
        # shlex.quote is the preferred, robust way in Python 3.3+
        quoted_arg = shlex.quote(arg)
        quoted_args.append(quoted_arg)

    return ' '.join(quoted_args)


def human_readable_size(size_bytes: int) -> str:
    """Converts a raw size in bytes to a human-readable string (e.g., 10 KB, 5.5 MB).

    Returns:
        A string representing the size in human-readable format.
    """
    if size_bytes is None:
        return "0 Bytes"

    if size_bytes == 0:
        return "0 Bytes"

    size_names = ("Bytes", "KB", "MB", "GB", "TB", "PB", "EB", "ZB", "YB")

    i = 0
    size = size_bytes
    while size >= 1024 and i < len(size_names) - 1:
        size /= 1024
        i += 1

    if i == 0:
        return f"{size_bytes} {size_names[i]}"
    return f"{size:.2f} {size_names[i]}"


def is_valid_video_file(filename):
    """Checks if a file meets all the criteria:
    1. Its basename does not start with one of SKIP_PREFIXES
       ('TEMP.', 'ORIG.' or 'SAMPLE.').
    2. Has a common video file extension (case-insensitive).

    Callers pass full/absolute paths,
    so the prefix check must be applied to the basename only.
    Checking the whole path (as an absolute path never
    starts with 'TEMP.' etc.) silently disabled the filter.
    """

    if os.path.basename(filename).startswith(SKIP_PREFIXES):
        return False

    _, ext = os.path.splitext(filename)

    if ext.lower() not in VIDEO_EXTENSIONS:
        return False

    return True


def get_candidate_video_files(file_args):
    """Gather candidate video file paths from command-line arguments.

    Args: file_args: List of file/directory paths or "-" for stdin

    Returns: tuple: (paths_to_probe, read_pipe)
            - paths_to_probe: List of absolute file paths to probe
            - read_pipe: True if stdin was read (caller needs to restore TTY)
    """
    read_pipe = False
    enqueued_paths = set()
    paths_from_args = []

    # 1. Gather all unique, absolute paths from arguments and stdin
    for file_arg in file_args:
        if file_arg == "-":
            if not read_pipe:
                for line in sys.stdin.read().splitlines():
                    if line:
                        abs_path = os.path.abspath(line)
                        if abs_path not in enqueued_paths:
                            paths_from_args.append(abs_path)
                            enqueued_paths.add(abs_path)
                read_pipe = True
        else:
            abs_path = os.path.abspath(file_arg)
            if abs_path not in enqueued_paths:
                paths_from_args.append(abs_path)
                enqueued_paths.add(abs_path)

    directories = []
    immediate_files = []

    for path in paths_from_args:
        if not path:
            continue

        if os.path.isdir(path):
            directories.append(path)
            continue

        # Immediate file arguments (including paths read
        # from stdin) must exist and look like a video.
        # Otherwise probing yields no metadata and startup
        # would build a PathProbePair with a None probe.
        if not os.path.exists(path):
            print(f"Warning: skipping missing path: {path}", file=sys.stderr)
            continue
        if not os.path.isfile(path):
            print(f"Warning: skipping non-regular file: {path}", file=sys.stderr)
            continue
        if not is_valid_video_file(path):
            print(f"Warning: skipping non-video file: {path}", file=sys.stderr)
            continue
        immediate_files.append(path)

    directories.sort(key=str.lower)

    immediate_files.sort(key=str.lower)

    paths_to_probe = []

    for dir_path in directories:
        group_files = []

        for root, dirs, files in os.walk(dir_path):

            # Skip trash/recycle/snapshot/system directories (modify
            # in-place so os.walk does not descend into them)
            dirs[:] = [d for d in dirs if not is_excluded_directory(d)]

            # This ensures predictable traversal order of subdirectories
            dirs.sort(key=str.lower)

            files.sort(key=str.lower)

            for file_name in files:
                full_path = os.path.join(root, file_name)

                if is_valid_video_file(full_path):
                    if full_path not in enqueued_paths:
                        group_files.append(full_path)
                        enqueued_paths.add(full_path)

        paths_to_probe.extend(group_files)

    paths_to_probe.extend(immediate_files)

    return paths_to_probe, read_pipe


def standard_name(pathname: str, height: int, quality: int,
                  codec: str = 'hevc') -> tuple[bool, str]:
    """Create a standardized filename for a video file.

    If "parsed" creates a simple standard name from the title
    and episode number (if episode) OR title and year (if movie).
    Otherwise purges common H.264/AVC/Xvid/DivX and height tokens.
    Appends the height, codec tag (`x265` for HEVC, `av1` for AV1),
    quality placeholder, and `recode`.

    Args:
     * pathname: Path to video file
     * height: Actual video height in pixels
     * quality: Quality parameter for encoding (CRF value)
     * codec: Target codec used for the filename tag

    Returns: tuple: (changed, new_name)
            - changed: Whether the name was modified
            - new_name: Standardized filename
    """
    tag = 'x265' if codec == 'hevc' else codec

    def finish_name(name, basename):
        name += f' {height}p {tag}-cmf{quality} recode'
        name = re.sub(r'[\s\.\-]+', '.', name)
        if name.startswith('.'):
            name = basename.split('.')[0] + name
        return bool(name != corename), f'{name}.mkv'

    corename, _ = os.path.splitext(os.path.basename(pathname))
    parsed = VideoParser(pathname)
    if parsed.is_movie_year() or parsed.is_tv_episode():
        if not parsed.title or not parsed.title.strip():
            pass # Fall through to normal renaming if title is empty
        elif parsed.is_tv_episode():
            name = parsed.title
            if parsed.year:
                name += f' {parsed.year}'
            name += f' s{parsed.season:02d}e{parsed.episode:02d}'
            name += f'-{parsed.episode_hi:02d}' if parsed.episode_hi else ''
            return finish_name(name, corename)
        else:
            name = f'{parsed.title} {parsed.year}'
            return finish_name(name, corename)

    name = corename

    # The leading separator is included in the match so that purging
    # e.g. ".x264" or ".1080p" doesn't leave a stray delimiter behind.
    purges = r'[xh]\.?264|avc|xvid|divx'
    purges += r'|\d+[pik]|UHD'
    pattern = r'[^a-z0-9](?:' + purges + r')\b'
    regex = re.compile(pattern, re.IGNORECASE)
    name = regex.sub('', name)

    return finish_name(name, corename)
