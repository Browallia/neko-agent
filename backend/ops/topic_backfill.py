"""Inspect or repair a bounded slice of unclassified historical turns."""

import argparse
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path


def _bounded(minimum, maximum):
    def parse(value):
        number = int(value)
        if not minimum <= number <= maximum:
            raise argparse.ArgumentTypeError(f"须在 {minimum}–{maximum} 之间")
        return number
    return parse


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", required=True, type=Path, help="已初始化的数据目录（含 agent.sqlite3）")
    parser.add_argument("--days", type=_bounded(1, 3650), default=30)
    parser.add_argument("--batch-size", type=_bounded(1, 25), default=25, help="主题聚类每批条数")
    parser.add_argument("--max-batches", type=_bounded(1, 6), default=1, help="每阶段的批数上限")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="默认，只读统计，不调用模型")
    mode.add_argument("--apply", action="store_true", help="显式允许写入数据库及派生记忆")
    args = parser.parse_args(argv)
    root = args.home.expanduser().resolve()
    path = root / "agent.sqlite3"
    if not path.is_file():
        parser.error(f"未找到数据库：{path}")
    os.environ["PERSONAL_AGENT_HOME"] = str(root)

    from backend.core import storage
    from backend.knowledge import topic_backfill, topics

    if storage.ROOT != root:
        parser.error("当前进程的存储配置与 --home 不一致；请用独立 CLI 进程")
    now = datetime.now().astimezone()
    if not args.apply:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            result = {"mode": "dry-run", "days": args.days, "eligible_upper_bound": topic_backfill.counts(db, days=args.days, now=now)}
    else:
        from backend.runtime import aux_llm, budget_guard

        if not aux_llm.internal_routes():
            parser.error("未配置可用辅助模型；请先在该数据目录配置辅助模型")
        with budget_guard.dreaming_run():
            result = topics.backfill_topics(now, days=args.days, batch_size=args.batch_size,
                                           max_batches=args.max_batches, lane="manual")
        # No conversation snippets or model explanations need to be emitted by this CLI.
        result["reclassified"] = len(result["reclassified"])
        result["mode"] = "apply"
        if not result.get("busy"):
            with storage.database() as db:
                result["open_cursors"] = topic_backfill.open_cursors(db, "manual", args.days)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 2 if result.get("busy") else 0


if __name__ == "__main__":
    raise SystemExit(main())
