from __future__ import annotations

import argparse
from dataclasses import replace
import json
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tools.knowledge.config import DEFAULT_KNOWLEDGE_CONFIG_PATH, load_knowledge_config
from tools.knowledge.embeddings import create_embedding_model
from tools.knowledge.indexes.chat_history import BATCH_SIZE, index_chat_history_collection
from tools.knowledge.stores.qdrant import create_qdrant_client

BULK_QDRANT_MIN_TIMEOUT_SECONDS = 30.0


def _format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    minutes, secs = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h{minutes:02d}m{secs:02d}s"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def format_index_progress(done: int, total: int, elapsed_seconds: float) -> str:
    """Format a compact progress line with percentage, elapsed time, and ETA."""
    if total <= 0:
        return f"Indexed {done} chat-history records (elapsed {_format_duration(elapsed_seconds)})"
    pct = min(100.0, (done / total) * 100.0)
    if done > 0 and done < total and elapsed_seconds > 0:
        eta_seconds = elapsed_seconds * (total - done) / done
        eta_part = f", ETA ~{_format_duration(eta_seconds)}"
    elif done >= total:
        eta_part = ", done"
    else:
        eta_part = ""
    return (
        f"Indexed {done} / {total} chat-history records "
        f"({pct:.1f}%, elapsed {_format_duration(elapsed_seconds)}{eta_part})"
    )


def count_chat_history_preview(chat_history_dir: Path) -> dict:
    """Return a small dry-run preview for chat-history evidence indexing."""
    from tools.knowledge.indexes.chat_history import iter_chat_history_records

    records = list(iter_chat_history_records(chat_history_dir))
    return {
        "chat_history_dir": str(chat_history_dir),
        "record_count": len(records),
        "sample": records[:3],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Index local chat history into the normal Qdrant evidence collection. "
            "Default mode is a safe dry-run preview."
        )
    )
    parser.add_argument(
        "--chat-history-dir",
        type=Path,
        default=Path(".agent_chat_history"),
        help="Directory containing persisted chat history files.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_KNOWLEDGE_CONFIG_PATH,
        help="Knowledge config path.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write dry-run preview JSON. Defaults to stdout.",
    )
    parser.add_argument(
        "--write-qdrant",
        action="store_true",
        help="Write to local Qdrant. Without this flag, only a dry-run preview is produced.",
    )
    args = parser.parse_args(argv)

    preview = count_chat_history_preview(args.chat_history_dir)
    text = json.dumps(preview, ensure_ascii=False, indent=2)
    if args.output is None:
        print(text)
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")

    if args.write_qdrant:
        config = load_knowledge_config(args.config).qdrant
        bulk_config = replace(
            config,
            timeout_seconds=max(config.timeout_seconds, BULK_QDRANT_MIN_TIMEOUT_SECONDS),
        )
        total_records = int(preview["record_count"])
        print(
            f"Loading embedding model ({bulk_config.embedding_backend}: "
            f"{bulk_config.embedding_model or 'default'})...",
            file=sys.stderr,
            flush=True,
        )
        embedding_model = create_embedding_model(bulk_config)
        client = create_qdrant_client(bulk_config)
        print(
            f"Embedding and indexing {total_records} chat-history records "
            f"in batches of {BATCH_SIZE}...",
            file=sys.stderr,
            flush=True,
        )
        started = time.monotonic()
        indexed_count = index_chat_history_collection(
            client=client,
            config=bulk_config,
            root=args.chat_history_dir,
            embedding_model=embedding_model,
            progress=lambda count: print(
                format_index_progress(count, total_records, time.monotonic() - started),
                file=sys.stderr,
                flush=True,
            ),
        )
        print(
            f"Indexed {indexed_count} chat-history records into "
            f"{bulk_config.data_collections['chat_history'].collection!r} "
            f"in {_format_duration(time.monotonic() - started)}.",
            file=sys.stderr,
            flush=True,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
