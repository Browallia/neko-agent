"""SQLite schema for host notification decisions and declarative watches."""

DEFAULT_WATCH_DAILY_CALLS = 18


def ensure_schema(db):
    # Run under init's writer transaction, before creating any watch FKs. The
    # old implicit UNIQUE index cannot be dropped independently of its table.
    if any(
        row["origin"] == "u"
        and [
            col["name"]
            for col in db.execute(
                "SELECT name FROM pragma_index_info(?)", (row["name"],)
            )
        ]
        == ["kind", "at"]
        for row in db.execute("PRAGMA index_list(schedules)")
    ):
        columns = "id,kind,at,enabled,last_run,result,last_scheduled_day,weekday"
        db.execute("""CREATE TABLE schedules_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, at TEXT NOT NULL,
            enabled INTEGER DEFAULT 1, last_run TEXT, result TEXT,
            last_scheduled_day TEXT, weekday INTEGER)""")
        db.execute(
            f"INSERT INTO schedules_new ({columns}) SELECT {columns} FROM schedules"
        )
        db.execute("DROP TABLE schedules")
        db.execute("ALTER TABLE schedules_new RENAME TO schedules")
    for sql in (
        """CREATE UNIQUE INDEX IF NOT EXISTS uq_schedules_system_kind_at
           ON schedules(kind,at) WHERE kind IN ('morning','dreaming','weekly_briefing')""",
        f"""CREATE TABLE IF NOT EXISTS watch_specs (
            schedule_id INTEGER PRIMARY KEY REFERENCES schedules(id) ON DELETE CASCADE,
            name TEXT NOT NULL, instruction TEXT NOT NULL,
            schedule_mode TEXT NOT NULL DEFAULT 'daily' CHECK(schedule_mode IN ('daily','weekly','interval')),
            interval_minutes INTEGER CHECK(interval_minutes BETWEEN 15 AND 1440),
            weekdays_json TEXT CHECK(json_valid(weekdays_json)),
            active_window_start TEXT, active_window_end TEXT,
            gate_type TEXT NOT NULL DEFAULT 'web_hash' CHECK(gate_type IN
                ('web_hash','web_selector','json_field','approved_probe','llm_only')),
            gate_config_json TEXT NOT NULL DEFAULT '{{}}' CHECK(json_valid(gate_config_json)),
            execution_mode TEXT NOT NULL DEFAULT 'aux_llm' CHECK(execution_mode='aux_llm'),
            notify_policy TEXT NOT NULL DEFAULT 'auto' CHECK(notify_policy IN
                ('auto','push_now','feed_only','morning_only','silent_log')),
            notify_on_init INTEGER NOT NULL DEFAULT 0,
            target_space TEXT REFERENCES spaces(slug) ON DELETE SET NULL,
            target_topic_id INTEGER REFERENCES space_topics(id) ON DELETE SET NULL,
            last_gate_hash TEXT, last_gate_etag TEXT, last_gate_last_modified TEXT,
            last_gate_snippet TEXT NOT NULL DEFAULT '', last_gate_checked_at TEXT, last_changed_at TEXT,
            max_llm_runs_per_day INTEGER NOT NULL DEFAULT {DEFAULT_WATCH_DAILY_CALLS} CHECK(max_llm_runs_per_day BETWEEN 1 AND 24),
            llm_runs_day TEXT, llm_runs_today INTEGER NOT NULL DEFAULT 0,
            consecutive_errors INTEGER NOT NULL DEFAULT 0, cooldown_until TEXT,
            next_run_at TEXT, lease_until TEXT, running_run_id INTEGER,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            CHECK((schedule_mode='interval')=(interval_minutes IS NOT NULL))
        )""",
        "CREATE INDEX IF NOT EXISTS idx_watch_specs_next_run ON watch_specs(next_run_at)",
        """CREATE TABLE IF NOT EXISTS delivery_gate_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, source_kind TEXT NOT NULL, source_id TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT 'general',
            severity TEXT NOT NULL DEFAULT 'normal' CHECK(severity IN ('info','normal','warning','urgent')),
            dedup_key TEXT NOT NULL DEFAULT '',
            content_hash TEXT NOT NULL, title TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '',
            disposition TEXT NOT NULL CHECK(disposition IN ('push_now','feed_silent','defer_morning','drop')),
            reason TEXT NOT NULL, channel_id TEXT NOT NULL DEFAULT '',
            message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
            quota_bucket TEXT NOT NULL DEFAULT '', quota_day TEXT NOT NULL DEFAULT '',
            delivery_state TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL
        )""",
        """CREATE INDEX IF NOT EXISTS idx_dgl_dedup_time ON delivery_gate_log(dedup_key,created_at DESC)
           WHERE dedup_key <> ''""",
        "CREATE INDEX IF NOT EXISTS idx_dgl_hash_time ON delivery_gate_log(content_hash,created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_dgl_created ON delivery_gate_log(created_at DESC)",
        """CREATE TABLE IF NOT EXISTS watch_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            schedule_id INTEGER NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
            trigger_kind TEXT NOT NULL CHECK(trigger_kind IN ('scheduled','manual')),
            status TEXT NOT NULL CHECK(status IN ('running','done','error','interrupted')),
            outcome TEXT NOT NULL DEFAULT '' CHECK(outcome IN ('', 'baseline_init', 'gate_304',
                'gate_unchanged', 'gate_filtered', 'llm_vetoed', 'changed_pushed', 'changed_feed',
                'changed_morning', 'changed_dropped', 'budget_skipped', 'noisy_paused',
                'fetch_error', 'llm_error', 'interrupted')),
            gate_hash TEXT, diff_preview TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '',
            disposition TEXT CHECK(disposition IN ('push_now','feed_silent','defer_morning','drop')),
            gate_decision_id INTEGER REFERENCES delivery_gate_log(id) ON DELETE SET NULL,
            message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
            tokens_used INTEGER NOT NULL DEFAULT 0, duration_ms INTEGER NOT NULL DEFAULT 0,
            error TEXT NOT NULL DEFAULT '', started_at TEXT NOT NULL, finished_at TEXT
        )""",
        "CREATE INDEX IF NOT EXISTS idx_watch_runs_sched_id ON watch_runs(schedule_id,id DESC)",
        "CREATE INDEX IF NOT EXISTS idx_watch_runs_started ON watch_runs(started_at)",
        """CREATE TABLE IF NOT EXISTS delivery_daily_quota (
            day TEXT PRIMARY KEY, used_normal INTEGER NOT NULL DEFAULT 0,
            used_urgent INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS delivery_deferred_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT, target_day TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','delivered','dismissed','expired')),
            source_kind TEXT NOT NULL, source_id TEXT NOT NULL, collapse_key TEXT NOT NULL,
            severity TEXT NOT NULL, urgency_rank INTEGER NOT NULL,
            title TEXT NOT NULL, summary TEXT NOT NULL, url TEXT NOT NULL DEFAULT '',
            target_space TEXT, target_topic_id INTEGER, reason TEXT NOT NULL,
            occurrence_count INTEGER NOT NULL DEFAULT 1,
            gate_decision_id INTEGER REFERENCES delivery_gate_log(id) ON DELETE SET NULL,
            delivered_message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, delivered_at TEXT
        )""",
        """CREATE UNIQUE INDEX IF NOT EXISTS uq_deferred_queued_collapse
           ON delivery_deferred_items(target_day,collapse_key) WHERE status='queued'""",
        """CREATE INDEX IF NOT EXISTS idx_deferred_due
           ON delivery_deferred_items(status,target_day,urgency_rank DESC,updated_at DESC)""",
    ):
        db.execute(sql)

    columns = {row["name"] for row in db.execute("PRAGMA table_info(delivery_deferred_items)")}
    for name, definition in (
        ("event_type", "TEXT NOT NULL DEFAULT ''"),
        ("subject_attempt", "INTEGER"),
        ("root_subtask_id", "INTEGER"),
        ("meta_json", "TEXT NOT NULL DEFAULT '{}'"),
    ):
        if name not in columns:
            db.execute(f"ALTER TABLE delivery_deferred_items ADD COLUMN {name} {definition}")
