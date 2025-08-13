#!/usr/bin/env python3

import argparse
import csv
import json
import re
import sys
from dataclasses import dataclass, asdict
from datetime import datetime
from typing import Iterable, List, Optional, Tuple


# Supported header formats (Android/iOS, 12h/24h, with/without brackets)
BRACKET_HEADER_RE = re.compile(
    r"^\[\s*(?P<date>\d{1,2}[\/.\-]\d{1,2}[\/.\-]\d{2,4}),\s*"
    r"(?P<time>\d{1,2}:\d{2}(?::\d{2})?)\s*(?P<ampm>AM|PM|am|pm)?\s*\]\s(?P<rest>.*)$"
)

# Hyphen can be '-' or '–' (en dash)
DASH_HEADER_RE = re.compile(
    r"^(?P<date>\d{1,2}[\/.\-]\d{1,2}[\/.\-]\d{2,4}),?\s*"
    r"(?P<time>\d{1,2}:\d{2}(?::\d{2})?)\s*(?P<ampm>AM|PM|am|pm)?\s*[\-–]\s*(?P<rest>.*)$"
)

AUTHOR_SPLIT_RE = re.compile(r"^(?P<author>[^:]+?):\s(?P<message>.*)$")


@dataclass
class ChatMessage:
    timestamp: datetime
    author: Optional[str]
    text: str
    is_system: bool

    def to_json_safe(self) -> dict:
        d = asdict(self)
        # Convert datetime to ISO8601 for JSON serialization
        d["timestamp"] = self.timestamp.isoformat()
        return d


def normalize_date_separators(date_str: str) -> str:
    return date_str.replace("-", "/").replace(".", "/")


def parse_datetime(
    date_str: str,
    time_str: str,
    ampm: Optional[str],
    dayfirst: bool,
) -> datetime:
    """Parse date/time across formats. Chooses between day-first and month-first.

    Tries several format strings with seconds/no-seconds and 12h/24h.
    """
    date_str = normalize_date_separators(date_str.strip())
    time_str = time_str.strip()
    has_seconds = time_str.count(":") == 2
    is_12h = ampm is not None and len(ampm) > 0

    # Build candidate format strings
    date_parts = date_str.split("/")
    if len(date_parts) != 3:
        raise ValueError(f"Unrecognized date format: {date_str}")
    year_token = "%Y" if len(date_parts[2]) == 4 else "%y"

    if dayfirst:
        date_fmt = f"%d/%m/{year_token}"
    else:
        date_fmt = f"%m/%d/{year_token}"

    if is_12h:
        time_fmt = "%I:%M:%S %p" if has_seconds else "%I:%M %p"
        dt_str = f"{date_str} {time_str} {ampm.upper()}".strip()
        fmt = f"{date_fmt} {time_fmt}"
        return datetime.strptime(dt_str, fmt)
    else:
        time_fmt = "%H:%M:%S" if has_seconds else "%H:%M"
        dt_str = f"{date_str} {time_str}".strip()
        fmt = f"{date_fmt} {time_fmt}"
        return datetime.strptime(dt_str, fmt)


def maybe_parse_header(line: str) -> Optional[Tuple[str, str, Optional[str], str]]:
    """Try to parse a header line. Returns (date, time, ampm, rest) or None."""
    m = BRACKET_HEADER_RE.match(line)
    if m:
        return m.group("date"), m.group("time"), m.group("ampm"), m.group("rest")
    m = DASH_HEADER_RE.match(line)
    if m:
        return m.group("date"), m.group("time"), m.group("ampm"), m.group("rest")
    return None


def split_author_and_text(rest: str) -> Tuple[Optional[str], str, bool]:
    """Split the rest of the header into (author, text, is_system)."""
    m = AUTHOR_SPLIT_RE.match(rest)
    if m:
        return m.group("author").strip(), m.group("message"), False
    # System message (no author colon)
    return None, rest, True


def guess_dayfirst(lines: Iterable[str], sample_limit: int = 100) -> bool:
    """Guess whether the chat uses day-first dates by inspecting samples.

    Heuristic: If any parsed headers show first number > 12, it's day-first.
    Otherwise default to month-first.
    """
    count_checked = 0
    for raw in lines:
        if count_checked >= sample_limit:
            break
        header = maybe_parse_header(raw)
        if not header:
            continue
        date_str = normalize_date_separators(header[0])
        parts = date_str.split("/")
        if len(parts) != 3:
            continue
        first = parts[0]
        try:
            first_num = int(first)
        except ValueError:
            continue
        if first_num > 12:
            return True
        count_checked += 1
    return False


def read_lines_with_encoding_fallback(path: str) -> List[str]:
    encodings = ["utf-8", "utf-8-sig", "cp1252", "latin-1"]
    last_error = None
    for enc in encodings:
        try:
            with open(path, "r", encoding=enc, errors="strict") as f:
                return f.read().splitlines()
        except Exception as e:  # noqa: BLE001
            last_error = e
    # Fallback with replacement characters rather than failing hard
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read().splitlines()


def parse_chat(
    lines: Iterable[str],
    dayfirst: Optional[bool] = None,
) -> List[ChatMessage]:
    # If dayfirst unspecified, perform a guess pass
    lines_list = list(lines)
    effective_dayfirst = guess_dayfirst(lines_list) if dayfirst is None else dayfirst

    messages: List[ChatMessage] = []

    current_date: Optional[str] = None
    current_time: Optional[str] = None
    current_ampm: Optional[str] = None
    current_author: Optional[str] = None
    current_is_system: bool = False
    current_lines: List[str] = []

    def flush_current():
        nonlocal current_date, current_time, current_ampm, current_author, current_is_system, current_lines
        if current_date is None:
            return
        try:
            ts = parse_datetime(current_date, current_time or "00:00", current_ampm, effective_dayfirst)
        except Exception as e:  # noqa: BLE001
            # If timestamp parsing fails, degrade gracefully by skipping message
            # Alternatively, we could attach None, but we want a deterministic schema
            # Print to stderr for visibility
            print(f"Warning: skipping message due to datetime parse error: {e}", file=sys.stderr)
            # Reset and skip
            current_date = None
            current_time = None
            current_ampm = None
            current_author = None
            current_is_system = False
            current_lines = []
            return
        text = "\n".join(current_lines).rstrip("\n")
        messages.append(
            ChatMessage(timestamp=ts, author=current_author, text=text, is_system=current_is_system)
        )
        # Reset
        current_date = None
        current_time = None
        current_ampm = None
        current_author = None
        current_is_system = False
        current_lines = []

    for raw in lines_list:
        header = maybe_parse_header(raw)
        if header:
            # Starting a new message
            flush_current()
            h_date, h_time, h_ampm, rest = header
            author, first_text, is_system = split_author_and_text(rest)
            current_date = h_date
            current_time = h_time
            current_ampm = h_ampm
            current_author = author
            current_is_system = is_system
            current_lines = [first_text]
        else:
            # Continuation of previous message
            if current_date is None:
                # Ignore stray lines until a header is found
                continue
            current_lines.append(raw)

    # Flush last message
    flush_current()

    return messages


def filter_messages(
    messages: List[ChatMessage], include_system: bool, only_author: Optional[str]
) -> List[ChatMessage]:
    def include(msg: ChatMessage) -> bool:
        if not include_system and msg.is_system:
            return False
        if only_author is not None:
            return (msg.author or "").strip() == only_author.strip()
        return True

    return [m for m in messages if include(m)]


def write_json(messages: List[ChatMessage], out_path: Optional[str]) -> None:
    data = [m.to_json_safe() for m in messages]
    text = json.dumps(data, ensure_ascii=False, indent=2)
    if out_path:
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(text)
    else:
        sys.stdout.write(text + "\n")


def write_csv(messages: List[ChatMessage], out_path: Optional[str]) -> None:
    fieldnames = ["timestamp", "author", "text", "is_system"]

    def row_iter():
        for m in messages:
            yield {
                "timestamp": m.timestamp.isoformat(),
                "author": m.author or "",
                "text": m.text,
                "is_system": "true" if m.is_system else "false",
            }

    if out_path:
        with open(out_path, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for row in row_iter():
                writer.writerow(row)
    else:
        writer = csv.DictWriter(sys.stdout, fieldnames=fieldnames)
        writer.writeheader()
        for row in row_iter():
            writer.writerow(row)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Extract posts/messages from an exported WhatsApp chat file (Android/iOS).\n"
            "Outputs JSON or CSV. Handles multi-line messages, 12/24h time, and varied locales."
        )
    )
    parser.add_argument("input", help="Path to exported chat text file (e.g., _chat.txt)")
    parser.add_argument(
        "--format",
        choices=["json", "csv"],
        default="json",
        help="Output format (default: json)",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="Output file path. If omitted, writes to stdout",
    )
    parser.add_argument(
        "--dayfirst",
        action="store_true",
        help="Treat dates as day-first (DD/MM). If omitted, the parser will auto-guess",
    )
    parser.add_argument(
        "--monthfirst",
        action="store_true",
        help="Treat dates as month-first (MM/DD). Overrides --dayfirst and auto-guess",
    )
    parser.add_argument(
        "--include-system",
        action="store_true",
        help="Include system messages (e.g., 'Messages to this chat are now secured...')",
    )
    parser.add_argument(
        "--only-author",
        default=None,
        help="If provided, only include messages by the exact author name",
    )

    args = parser.parse_args(argv)

    # Resolve day-first preference
    effective_dayfirst: Optional[bool]
    if args.monthfirst:
        effective_dayfirst = False
    elif args.dayfirst:
        effective_dayfirst = True
    else:
        effective_dayfirst = None  # auto-guess

    lines = read_lines_with_encoding_fallback(args.input)
    messages = parse_chat(lines, dayfirst=effective_dayfirst)
    messages = filter_messages(messages, include_system=args.include_system, only_author=args.only_author)

    if args.format == "json":
        write_json(messages, args.out)
    else:
        write_csv(messages, args.out)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())