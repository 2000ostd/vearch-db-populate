"""
Import PlayPhrase-style JSON clips into the Postgres schema defined by Alembic.
"""

import argparse
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from rich.progress import (
    Progress,
    BarColumn,
    MofNCompleteColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
    SpinnerColumn,
    TextColumn,
)

from sqlalchemy import (
    Column,
    ForeignKey,
    Integer,
    String,
    create_engine,
    select,
)
from sqlalchemy.orm import declarative_base, relationship, Session

# ---------- Defaults (override via CLI flags) ----------

DEFAULT_JSON_PATH = "database.json"
# DEFAULT_JSON_PATH = "data/videos_0.json"
DEFAULT_DB_URL = "postgresql+psycopg://postgres:13kaveh79@localhost:5432/vearch_dev"

# Names used in clip_type.text for different kinds of clips
MOVIE_CLIP_TYPE_TEXT = "movie"
SERIES_CLIP_TYPE_TEXT = "series"

Base = declarative_base()


class ClipType(Base):
    __tablename__ = "clip_type"

    id = Column(Integer, primary_key=True)
    text = Column(String(100), nullable=False, unique=True)


class Clip(Base):
    __tablename__ = "clip"

    id = Column(Integer, primary_key=True)
    # CHANGED: column name aligned with Alembic schema (telegram_file_id)
    telegram_file_id = Column(String(200), nullable=True)
    title = Column(String(200), nullable=True)
    clip_type_id = Column(
        Integer, ForeignKey("clip_type.id", ondelete="RESTRICT"), nullable=False
    )
    source_url = Column(String(500), nullable=False)
    storage_url = Column(String(500), nullable=True)
    # NOTE: the `search` column exists in the DB as TSVECTOR, but we *deliberately*
    # do not map it here so that we never accidentally write to it.

    # Duration moved from TV to Clip
    duration = Column(Integer, nullable=True)

    type = relationship("ClipType")
    tv = relationship("Tv", uselist=False, back_populates="clip")
    words = relationship("Word", back_populates="clip", cascade="all, delete-orphan")


class Tv(Base):
    __tablename__ = "tv"

    id = Column(Integer, ForeignKey("clip.id", ondelete="CASCADE"), primary_key=True)
    imdb_id = Column(String(50), nullable=True)
    start_offset_ms = Column(Integer, nullable=False)
    season = Column(Integer, nullable=True)
    episode = Column(Integer, nullable=True)

    clip = relationship("Clip", back_populates="tv")


class Word(Base):
    __tablename__ = "word"

    id = Column(Integer, primary_key=True)
    clip_id = Column(Integer, ForeignKey("clip.id", ondelete="CASCADE"), nullable=False)
    text = Column(String(200), nullable=False)
    start_ms = Column(Integer, nullable=False)
    end_ms = Column(Integer, nullable=False)

    clip = relationship("Clip", back_populates="words")


@dataclass
class ParsedInfo:
    is_series: bool
    title: str
    start_offset_ms: int
    season: Optional[int]
    episode: Optional[int]


TIME_RE = re.compile(r"\[(?P<h>\d{2}):(?P<m>\d{2}):(?P<s>\d{2})\]")
SERIES_RE = re.compile(
    r"""
    ^\s*
    (?P<title>.+?)           # series title
    \s*/\s*
    (?P<season>\d+)
    \s*/\s*
    (?P<episode>\d+)
    \s*
    \([^)]*\)                # (year) or similar, ignored
    \s*
    \[(?P<h>\d{2}):(?P<m>\d{2}):(?P<s>\d{2})\]
    \s*$
    """,
    re.VERBOSE,
)
MOVIE_RE = re.compile(
    r"""
    ^\s*
    (?P<title>.+?)           # movie title
    \s*
    \([^)]*\)                # (year) or similar, ignored
    \s*
    \[(?P<h>\d{2}):(?P<m>\d{2}):(?P<s>\d{2})\]
    \s*$
    """,
    re.VERBOSE,
)


def hms_to_ms(h: int, m: int, s: int) -> int:
    return ((h * 60 + m) * 60 + s) * 1000


def parse_info(info: str) -> ParsedInfo:
    """
    Parse the `video-info.info` field.

    Handles:
    - "Friends / 9 / 23 (2003) [00:17:18]"  -> series
    - "Léon: The Professional (1994) [00:53:47]" -> movie
    """
    m = SERIES_RE.match(info)
    if m:
        h = int(m.group("h"))
        mm = int(m.group("m"))
        s = int(m.group("s"))
        season = int(m.group("season"))
        episode = int(m.group("episode"))
        return ParsedInfo(
            is_series=True,
            title=m.group("title").strip(),
            start_offset_ms=hms_to_ms(h, mm, s),
            season=season,
            episode=episode,
        )

    m = MOVIE_RE.match(info)
    if m:
        h = int(m.group("h"))
        mm = int(m.group("m"))
        s = int(m.group("s"))
        return ParsedInfo(
            is_series=False,
            title=m.group("title").strip(),
            start_offset_ms=hms_to_ms(h, mm, s),
            season=None,
            episode=None,
        )

    # Fallback: try to at least extract timecode
    m_time = TIME_RE.search(info)
    if not m_time:
        raise ValueError(f"Unable to parse info field (no timecode found): {info!r}")
    h = int(m_time.group("h"))
    mm = int(m_time.group("m"))
    s = int(m_time.group("s"))
    # Title is everything before the first '(' or '['
    title = re.split(r"\(|\[", info, 1)[0].strip()
    return ParsedInfo(
        is_series=False,
        title=title,
        start_offset_ms=hms_to_ms(h, mm, s),
        season=None,
        episode=None,
    )


def ensure_clip_types(session: Session) -> Dict[str, int]:
    """
    Ensure clip_type rows for MOVIE_CLIP_TYPE_TEXT and SERIES_CLIP_TYPE_TEXT exist.

    Returns a mapping: {'movie': id, 'series': id}.
    """
    needed = {MOVIE_CLIP_TYPE_TEXT, SERIES_CLIP_TYPE_TEXT}
    existing_rows = (
        session.execute(select(ClipType).where(ClipType.text.in_(needed)))
        .scalars()
        .all()
    )
    mapping: Dict[str, int] = {row.text: row.id for row in existing_rows}

    for text in needed:
        if text not in mapping:
            ct = ClipType(text=text)
            session.add(ct)
            session.flush()  # populate ct.id
            mapping[text] = ct.id

    return mapping


def build_tv_and_words_for_item(
    item: Dict[str, Any],
    clip: Clip,
    parsed: ParsedInfo,
) -> Tuple[Tv, List[Word]]:
    video_info = item.get("video-info", {}) or {}
    imdb_id = video_info.get("imdb")  # may be None
    words_raw = item.get("words") or []

    # Compute duration from word timings
    if words_raw:
        starts = [int(w["start"]) for w in words_raw]
        ends = [int(w["end"]) for w in words_raw]
        start_min = min(starts)
        end_max = max(ends)
        duration_ms = max(0, end_max - start_min)
    else:
        duration_ms = 0

    # Store duration on Clip (moved from TV)
    clip.duration = duration_ms

    tv = Tv(
        id=clip.id,
        imdb_id=imdb_id,
        start_offset_ms=parsed.start_offset_ms,
        season=parsed.season,
        episode=parsed.episode,
    )

    words: List[Word] = []
    for w in words_raw:
        words.append(
            Word(
                clip_id=clip.id,
                text=str(w["text"]),
                start_ms=int(w["start"]),
                end_ms=int(w["end"]),
            )
        )
    return tv, words


def import_clips(json_path: Path, db_url: str, batch_size: int = 500) -> None:
    # Load JSON
    with json_path.open("r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, list):
        raise ValueError("Top-level JSON structure must be a list of clip objects.")

    engine = create_engine(db_url, future=True)

    # Make sure clip_type has "movie" and "series"
    with Session(engine) as session:
        clip_type_ids = ensure_clip_types(session)
        session.commit()

    total_clips = len(data)
    engine.echo = False

    with (
        Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            TimeRemainingColumn(),
        ) as progress,
        Session(engine) as session,
    ):

        task = progress.add_task("Importing clips", total=total_clips)

        imported = 0
        total_words = 0

        for item in data:
            video_info = item.get("video-info", {}) or {}
            info_str = str(video_info.get("info", "")).strip()
            parsed = parse_info(info_str)

            # Decide clip type: movie vs series
            clip_type_text = (
                SERIES_CLIP_TYPE_TEXT if parsed.is_series else MOVIE_CLIP_TYPE_TEXT
            )
            clip_type_id = clip_type_ids[clip_type_text]

            # Title must come from the first part of `info` (parsed.title)
            clip_title = parsed.title

            # source_url must be taken from `video-url`
            source_url = str(item.get("video-url", "")).strip()[:500]

            # storage_url must be empty for all clips
            storage_url = None

            clip = Clip(
                telegram_file_id=None,
                title=clip_title[:200] if clip_title else None,
                clip_type_id=clip_type_id,
                source_url=source_url,
                storage_url=storage_url,
            )

            session.add(clip)
            session.flush()  # get clip.id from DB

            tv, words = build_tv_and_words_for_item(item, clip, parsed)
            session.add(tv)
            session.add_all(words)

            imported += 1
            total_words += len(words)

            if imported % batch_size == 0:
                session.commit()
                progress.update(
                    task,
                    advance=batch_size,
                    description=f"Importing clips (committed {imported}, words {total_words})",
                )

        # Commit any remaining rows
        session.commit()
        remaining = total_clips - progress.tasks[0].completed
        if remaining > 0:
            progress.update(
                task,
                advance=remaining,
                description=f"Import done ({imported} clips, {total_words} words)",
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="Import clips JSON into Postgres.")
    parser.add_argument(
        "--json",
        dest="json_path",
        default=DEFAULT_JSON_PATH,
        help=f"Path to clips JSON file (default: {DEFAULT_JSON_PATH})",
    )
    parser.add_argument(
        "--db-url",
        dest="db_url",
        default=DEFAULT_DB_URL,
        help=f"SQLAlchemy database URL (default: {DEFAULT_DB_URL})",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=500,
        help="Number of clips per transaction commit.",
    )

    args = parser.parse_args()

    json_path = Path(args.json_path)
    if not json_path.is_file():
        raise SystemExit(f"JSON file not found: {json_path}")

    import_clips(json_path=json_path, db_url=args.db_url, batch_size=args.batch_size)


if __name__ == "__main__":
    main()
