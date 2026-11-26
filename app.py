"""Flask web app for assembling a prop-continuity cut.

Run: `flask --app app run` or via `docker compose up`.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager

from flask import (
    Flask,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from continuity import Model, Prop, Shot, Take, analyze
from trimming import (
    Segment,
    cut_prop_ids,
    derive_presence,
    parse_segments,
    parse_trim,
)

DATABASE_PATH = os.environ.get("DATABASE_PATH", os.path.join("instance", "film.db"))
MAX_PROPS = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS props (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    states TEXT NOT NULL,
    position INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS shots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    position INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS takes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shot_id INTEGER NOT NULL REFERENCES shots(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    position INTEGER NOT NULL,
    locked INTEGER NOT NULL DEFAULT 0,
    trim_enabled INTEGER NOT NULL DEFAULT 0,
    trim_start INTEGER,
    trim_end INTEGER
);
CREATE TABLE IF NOT EXISTS take_props (
    take_id INTEGER NOT NULL REFERENCES takes(id) ON DELETE CASCADE,
    prop_id INTEGER NOT NULL REFERENCES props(id) ON DELETE CASCADE,
    entry_state TEXT NOT NULL,
    exit_state TEXT NOT NULL,
    PRIMARY KEY (take_id, prop_id)
);
-- Visible frame segments of the ORIGINAL material, per prop. Half-open
-- [start_frame, end_frame) ranges with one constant state; rows of one prop
-- never overlap. Kept independently of the trim range so pulling the range
-- back restores earlier annotations.
CREATE TABLE IF NOT EXISTS take_prop_segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    take_id INTEGER NOT NULL REFERENCES takes(id) ON DELETE CASCADE,
    prop_id INTEGER NOT NULL REFERENCES props(id) ON DELETE CASCADE,
    start_frame INTEGER NOT NULL,
    end_frame INTEGER NOT NULL,
    state TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_segments_take
    ON take_prop_segments (take_id, prop_id, start_frame);
"""

# Columns added after the initial release, applied idempotently to old files.
MIGRATIONS = (
    "ALTER TABLE takes ADD COLUMN trim_enabled INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE takes ADD COLUMN trim_start INTEGER",
    "ALTER TABLE takes ADD COLUMN trim_end INTEGER",
)

DEMO_PROP = ("杯子", ["满", "半", "空"])
DEMO_SHOTS = ["开场：桌面", "空镜：窗外", "特写：收回杯子"]
# (shot index, label, [(entry, exit), ...]) — the cup appears in shots 1 and 3
# only, so its shot-3 entry must match its shot-1 exit across the gap.
DEMO_TAKES = [
    (0, "A 满→半", [("满", "半")]),
    (0, "B 满→空", [("满", "空")]),
    (1, "A 窗外空镜", []),
    (1, "B 窗外空镜", []),
    (2, "A 半→空", [("半", "空")]),
    (2, "B 满→半", [("满", "半")]),
]


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY", "props-continuity-dev-key"),
        DATABASE_PATH=DATABASE_PATH,
    )
    if test_config:
        app.config.update(test_config)

    def db_path() -> str:
        path = app.config["DATABASE_PATH"]
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        return path

    def get_db() -> sqlite3.Connection:
        if "db" not in g:
            conn = sqlite3.connect(db_path(), isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA busy_timeout = 5000")
            g.db = conn
        return g.db

    @app.teardown_appcontext
    def close_db(exception=None):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    @contextmanager
    def transaction():
        """Explicit transaction that works with isolation_level=None."""
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except Exception:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")

    def init_db() -> None:
        conn = sqlite3.connect(db_path())
        try:
            conn.executescript(SCHEMA)
            existing = {
                row[1] for row in conn.execute("PRAGMA table_info(takes)").fetchall()
            }
            for statement in MIGRATIONS:
                column = statement.split("ADD COLUMN")[1].split()[0]
                if column not in existing:
                    conn.execute(statement)
            conn.commit()
        finally:
            conn.close()

    def load_model(conn: sqlite3.Connection) -> Model:
        prop_rows = conn.execute(
            "SELECT id, name, states FROM props ORDER BY position, id"
        ).fetchall()
        props = [
            Prop(id=row["id"], name=row["name"], states=tuple(json.loads(row["states"])))
            for row in prop_rows
        ]
        shot_rows = conn.execute(
            "SELECT id, title FROM shots ORDER BY position, id"
        ).fetchall()
        shots: list[Shot] = []
        for shot_row in shot_rows:
            take_rows = conn.execute(
                "SELECT id, label, position, locked, trim_enabled, "
                "trim_start, trim_end FROM takes "
                "WHERE shot_id = ? ORDER BY position, id",
                (shot_row["id"],),
            ).fetchall()
            takes = []
            for take_row in take_rows:
                presence_rows = conn.execute(
                    "SELECT prop_id, entry_state, exit_state FROM take_props "
                    "WHERE take_id = ?",
                    (take_row["id"],),
                ).fetchall()
                manual_presence = {
                    row["prop_id"]: (row["entry_state"], row["exit_state"])
                    for row in presence_rows
                }
                segment_rows = conn.execute(
                    "SELECT prop_id, start_frame, end_frame, state "
                    "FROM take_prop_segments WHERE take_id = ? "
                    "ORDER BY prop_id, start_frame, id",
                    (take_row["id"],),
                ).fetchall()
                segments_by_prop: dict[int, list[Segment]] = {}
                for row in segment_rows:
                    segments_by_prop.setdefault(row["prop_id"], []).append(
                        Segment(
                            start=row["start_frame"],
                            end=row["end_frame"],
                            state=row["state"],
                        )
                    )
                trim = None
                if take_row["trim_enabled"]:
                    trim = {
                        "enabled": True,
                        "start": take_row["trim_start"],
                        "end": take_row["trim_end"],
                    }
                    # Trial trimming overrides the manually registered pair
                    # with the states derived from the surviving frames; a prop
                    # fully cut away simply disappears from the dict.
                    presence = derive_presence(
                        segments_by_prop, trim["start"], trim["end"]
                    )
                else:
                    presence = manual_presence
                takes.append(
                    Take(
                        id=take_row["id"],
                        label=take_row["label"],
                        position=take_row["position"],
                        locked=bool(take_row["locked"]),
                        presence=presence,
                        trim=trim,
                        segments={
                            prop_id: [
                                (segment.start, segment.end, segment.state)
                                for segment in segments
                            ]
                            for prop_id, segments in segments_by_prop.items()
                        },
                    )
                )
            shots.append(
                Shot(
                    id=shot_row["id"],
                    title=shot_row["title"],
                    position=len(shots),
                    takes=takes,
                )
            )
        return Model(props=props, shots=shots)

    def next_position(conn: sqlite3.Connection, table: str, where: str = "", args=()):
        clause = f"WHERE {where}" if where else ""
        row = conn.execute(
            f"SELECT COALESCE(MAX(position), 0) + 1 AS next FROM {table} {clause}",
            args,
        ).fetchone()
        return row["next"]

    def renumber(conn: sqlite3.Connection, table: str, ids: list[int]) -> None:
        for position, item_id in enumerate(ids, start=1):
            conn.execute(
                f"UPDATE {table} SET position = ? WHERE id = ?", (position, item_id)
            )

    def form_presence(props: list[Prop], form) -> list[tuple[int, str, str]]:
        """Read per-prop appearance fields; raise ValueError on bad input."""
        rows = []
        for prop in props:
            if form.get(f"prop_{prop.id}_present") != "on":
                continue
            entry = form.get(f"prop_{prop.id}_entry", "")
            exit_state = form.get(f"prop_{prop.id}_exit", "")
            if entry not in prop.states or exit_state not in prop.states:
                raise ValueError(f"「{prop.name}」的入镜/离镜状态无效。")
            rows.append((prop.id, entry, exit_state))
        return rows

    def write_presence(conn, take_id: int, pairs: list[tuple[int, str, str]]) -> None:
        conn.execute("DELETE FROM take_props WHERE take_id = ?", (take_id,))
        for prop_id, entry, exit_state in pairs:
            conn.execute(
                "INSERT INTO take_props (take_id, prop_id, entry_state, exit_state) "
                "VALUES (?, ?, ?, ?)",
                (take_id, prop_id, entry, exit_state),
            )

    def build_view(model: Model, report: dict) -> dict:
        report_by_id = {shot["shot_id"]: shot for shot in report["shots"]}
        shots_view = []
        for shot in model.shots:
            status = report_by_id[shot.id]
            takes_view = []
            for take in shot.takes:
                pairs = [
                    {
                        "prop_id": prop.id,
                        "prop": prop.name,
                        "entry": take.presence[prop.id][0],
                        "exit": take.presence[prop.id][1],
                    }
                    for prop in model.props
                    if prop.id in take.presence
                ]
                take_status = status["take_status"][take.id]
                trim_view = None
                if take.trim:
                    cut_ids = cut_prop_ids(
                        {
                            prop_id: [Segment(*row) for row in rows]
                            for prop_id, rows in take.segments.items()
                        },
                        take.trim["start"],
                        take.trim["end"],
                    )
                    trim_view = {
                        "enabled": True,
                        "start": take.trim["start"],
                        "end": take.trim["end"],
                        "cut_prop_ids": cut_ids,
                        "cut_prop_names": [
                            prop.name
                            for prop in model.props
                            if prop.id in cut_ids
                        ],
                    }
                takes_view.append(
                    {
                        "id": take.id,
                        "label": take.label,
                        "locked": take.locked,
                        "pairs": pairs,
                        "presence_by_prop": dict(take.presence),
                        "viable": take_status["viable"],
                        "selected": take_status["selected"],
                        "trim": trim_view,
                        "segments": {
                            prop_id: [
                                {"start": row[0], "end": row[1], "state": row[2]}
                                for row in rows
                            ]
                            for prop_id, rows in take.segments.items()
                        },
                    }
                )
            shots_view.append(
                {
                    "id": shot.id,
                    "title": shot.title,
                    "position": shot.position,
                    "locked_take_id": status["locked_take_id"],
                    "selected_take_id": status["selected_take_id"],
                    "failing": status["failing"],
                    "takes": takes_view,
                }
            )
        takes_by_id = {
            take.id: (shot, take)
            for shot in model.shots
            for take in shot.takes
        }
        selection_view = []
        for item in report["selection"]:
            shot, take = takes_by_id[item["take_id"]]
            selection_view.append(
                {
                    "shot_id": shot.id,
                    "shot_title": shot.title,
                    "take_id": take.id,
                    "take_label": take.label,
                }
            )
        return {
            "props": [
                {"id": prop.id, "name": prop.name, "states": list(prop.states)}
                for prop in model.props
            ],
            "shots": shots_view,
            "selection": selection_view,
            "report": report,
        }

    @app.route("/")
    def index():
        model = load_model(get_db())
        report = analyze(model)
        view = build_view(model, report)
        return render_template("index.html", max_props=MAX_PROPS, **view)

    @app.post("/props")
    def add_prop():
        name = (request.form.get("name") or "").strip()
        raw_states = (request.form.get("states") or "").strip()
        states = [s.strip() for s in raw_states.replace("，", ",").split(",")]
        states = [s for s in states if s]
        conn = get_db()
        count = conn.execute("SELECT COUNT(*) AS n FROM props").fetchone()["n"]
        if count >= MAX_PROPS:
            flash(f"最多只能跟踪 {MAX_PROPS} 件道具。", "error")
        elif not name:
            flash("道具名称不能为空。", "error")
        elif len(states) < 1:
            flash("至少需要一个状态。", "error")
        elif len(set(states)) != len(states):
            flash("道具状态不能重复。", "error")
        else:
            with transaction() as tx:
                position = next_position(tx, "props")
                tx.execute(
                    "INSERT INTO props (name, states, position) VALUES (?, ?, ?)",
                    (name, json.dumps(states, ensure_ascii=False), position),
                )
            flash(f"已添加道具「{name}」。", "ok")
        return redirect(url_for("index"))

    @app.post("/props/<int:prop_id>/delete")
    def delete_prop(prop_id: int):
        with transaction() as tx:
            tx.execute("DELETE FROM props WHERE id = ?", (prop_id,))
            ids = [
                row["id"]
                for row in tx.execute("SELECT id FROM props ORDER BY position, id")
            ]
            renumber(tx, "props", ids)
        flash("已删除道具，相关素材中的出镜记录一并清除。", "ok")
        return redirect(url_for("index"))

    @app.post("/shots")
    def add_shot():
        title = (request.form.get("title") or "").strip()
        if not title:
            flash("镜头标题不能为空。", "error")
            return redirect(url_for("index"))
        with transaction() as tx:
            position = next_position(tx, "shots")
            tx.execute(
                "INSERT INTO shots (title, position) VALUES (?, ?)", (title, position)
            )
        flash(f"已添加入片镜头「{title}」。", "ok")
        return redirect(url_for("index"))

    @app.post("/shots/<int:shot_id>/delete")
    def delete_shot(shot_id: int):
        with transaction() as tx:
            tx.execute("DELETE FROM shots WHERE id = ?", (shot_id,))
            ids = [
                row["id"]
                for row in tx.execute("SELECT id FROM shots ORDER BY position, id")
            ]
            renumber(tx, "shots", ids)
        flash("已删除镜头及其素材。", "ok")
        return redirect(url_for("index"))

    @app.post("/shots/<int:shot_id>/move")
    def move_shot(shot_id: int):
        direction = request.form.get("direction", "up")
        with transaction() as tx:
            ids = [
                row["id"]
                for row in tx.execute("SELECT id FROM shots ORDER BY position, id")
            ]
            if shot_id in ids:
                index = ids.index(shot_id)
                swap = index - 1 if direction == "up" else index + 1
                if 0 <= swap < len(ids):
                    ids[index], ids[swap] = ids[swap], ids[index]
                    renumber(tx, "shots", ids)
        return redirect(url_for("index"))

    @app.post("/shots/<int:shot_id>/takes")
    def add_take(shot_id: int):
        conn = get_db()
        model = load_model(conn)
        props = model.props
        shot = next((s for s in model.shots if s.id == shot_id), None)
        if shot is None:
            flash("镜头不存在。", "error")
            return redirect(url_for("index"))
        label = (request.form.get("label") or "").strip()
        if not label:
            label = f"条次 {len(shot.takes) + 1}"
        try:
            pairs = form_presence(props, request.form)
            with transaction() as tx:
                position = next_position(tx, "takes", "shot_id = ?", (shot_id,))
                cursor = tx.execute(
                    "INSERT INTO takes (shot_id, label, position, locked) "
                    "VALUES (?, ?, ?, 0)",
                    (shot_id, label, position),
                )
                write_presence(tx, cursor.lastrowid, pairs)
        except ValueError as exc:
            flash(str(exc), "error")
        else:
            flash(f"已为「{shot.title}」添加素材「{label}」。", "ok")
        return redirect(url_for("index"))

    class RejectedByLock(Exception):
        """Raised inside a trim/edit transaction when a locked take's change
        would turn a previously solvable film unsolvable."""

    def replace_segments(
        conn, take_id: int, parsed: dict[int, list[Segment]]
    ) -> None:
        conn.execute(
            "DELETE FROM take_prop_segments WHERE take_id = ?", (take_id,)
        )
        for prop_id, segments in parsed.items():
            for segment in segments:
                conn.execute(
                    "INSERT INTO take_prop_segments "
                    "(take_id, prop_id, start_frame, end_frame, state) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (take_id, prop_id, segment.start, segment.end, segment.state),
                )

    def enforce_locked_continuity(conn, take: Take) -> None:
        """Reject a change to a locked take when it breaks a solvable film.

        Checked against the full in-transaction data. When the film was already
        unsolvable before the edit the change is allowed (it may be a repair);
        otherwise an unsolvable result rolls the whole transaction back.
        """
        if not take.locked:
            return
        report = analyze(load_model(conn))
        if not report["valid"]:
            raise RejectedByLock(
                "改动会让原本有解的全片变得无解（接不上："
                + (report["reason"] or "道具入镜状态与上次离镜状态不一致")
                + "），已保留原标注、裁切和候选。"
            )

    @app.post("/takes/<int:take_id>/edit")
    def edit_take(take_id: int):
        conn = get_db()
        model = load_model(conn)
        props = model.props
        take = next(
            (t for shot in model.shots for t in shot.takes if t.id == take_id), None
        )
        if take is None:
            flash("条次不存在。", "error")
            return redirect(url_for("index"))
        label = (request.form.get("label") or "").strip() or take.label
        try:
            pairs = form_presence(props, request.form)
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "UPDATE takes SET label = ? WHERE id = ?", (label, take_id)
                )
                write_presence(conn, take_id, pairs)
                enforce_locked_continuity(
                    conn,
                    next(
                        t
                        for shot in load_model(conn).shots
                        for t in shot.takes
                        if t.id == take_id
                    ),
                )
            except RejectedByLock as exc:
                conn.execute("ROLLBACK")
                flash(str(exc), "error")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")
                flash(f"已更新素材「{label}」。", "ok")
        except ValueError as exc:
            flash(str(exc), "error")
        return redirect(url_for("index"))

    @app.post("/takes/<int:take_id>/trim")
    def edit_trim(take_id: int):
        conn = get_db()
        model = load_model(conn)
        take = next(
            (t for shot in model.shots for t in shot.takes if t.id == take_id), None
        )
        if take is None:
            flash("条次不存在。", "error")
            return redirect(url_for("index"))

        enabled = request.form.get("trim_enabled") == "on"
        try:
            parsed = {
                prop.id: parse_segments(request.form, prop) for prop in model.props
            }
            trim_start = trim_end = None
            if enabled:
                trim_start, trim_end = parse_trim(
                    request.form.get("trim_start", ""),
                    request.form.get("trim_end", ""),
                )
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))

        conn.execute("BEGIN IMMEDIATE")
        try:
            # Segments are the original-material annotation and are always
            # saved, so widening the kept range later restores earlier states.
            replace_segments(conn, take_id, parsed)
            conn.execute(
                "UPDATE takes SET trim_enabled = ?, trim_start = ?, trim_end = ? "
                "WHERE id = ?",
                (1 if enabled else 0, trim_start, trim_end, take_id),
            )
            updated = next(
                t
                for shot in load_model(conn).shots
                for t in shot.takes
                if t.id == take_id
            )
            enforce_locked_continuity(conn, updated)
        except RejectedByLock as exc:
            conn.execute("ROLLBACK")
            flash(str(exc), "error")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")
            if enabled:
                cut = cut_prop_ids(
                    {
                        prop_id: [Segment(*row) for row in rows]
                        for prop_id, rows in updated.segments.items()
                    },
                    trim_start,
                    trim_end,
                )
                if cut:
                    names = "、".join(
                        prop.name
                        for prop in model.props
                        if prop.id in cut
                    )
                    flash(
                        f"已按帧号试裁素材「{updated.label}」：{names} 在保留范围内"
                        "没有可见帧，按未出镜处理；全片选片与候选已更新。",
                        "ok",
                    )
                else:
                    flash(
                        f"已按帧号试裁素材「{updated.label}」，全片选片与候选已更新。",
                        "ok",
                    )
            else:
                flash(
                    f"已停用素材「{updated.label}」的试裁，沿用原入离镜记录；"
                    "帧段标注仍保留，可随时重新启用。",
                    "ok",
                )
        return redirect(url_for("index"))

    @app.post("/takes/<int:take_id>/delete")
    def delete_take(take_id: int):
        with transaction() as tx:
            row = tx.execute(
                "SELECT shot_id FROM takes WHERE id = ?", (take_id,)
            ).fetchone()
            if row:
                tx.execute("DELETE FROM takes WHERE id = ?", (take_id,))
                ids = [
                    r["id"]
                    for r in tx.execute(
                        "SELECT id FROM takes WHERE shot_id = ? ORDER BY position, id",
                        (row["shot_id"],),
                    )
                ]
                renumber(tx, "takes", ids)
        flash("已删除素材条次。", "ok")
        return redirect(url_for("index"))

    @app.post("/takes/<int:take_id>/toggle-lock")
    def toggle_lock(take_id: int):
        conn = get_db()
        row = conn.execute("SELECT locked FROM takes WHERE id = ?", (take_id,)).fetchone()
        if row is None:
            flash("条次不存在。", "error")
            return redirect(url_for("index"))

        if not row["locked"]:
            # Validate the candidate lock before committing. If the new lock
            # leaves the film unsolvable, roll back so the previous locks and
            # candidate lists remain exactly as they were.
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("UPDATE takes SET locked = 1 WHERE id = ?", (take_id,))
                report = analyze(load_model(conn))
                if report["valid"]:
                    conn.execute("COMMIT")
                    flash("已锁定条次，全片候选已更新。", "ok")
                else:
                    conn.execute("ROLLBACK")
                    reason = f"原因：{report['reason']}" if report["reason"] else ""
                    flash(
                        "该条次无法锁定：锁定后全片无解，原锁定与候选保持不变。" + reason,
                        "error",
                    )
            except Exception:
                conn.execute("ROLLBACK")
                raise
        else:
            with transaction() as tx:
                tx.execute("UPDATE takes SET locked = 0 WHERE id = ?", (take_id,))
            flash("已解锁条次，全片候选已更新。", "ok")
        return redirect(url_for("index"))

    @app.get("/api/analysis")
    def api_analysis():
        return jsonify(analyze(load_model(get_db())))

    @app.post("/demo")
    def load_demo():
        with transaction() as tx:
            tx.execute("DELETE FROM take_props")
            tx.execute("DELETE FROM takes")
            tx.execute("DELETE FROM shots")
            tx.execute("DELETE FROM props")
            tx.execute(
                "DELETE FROM sqlite_sequence WHERE name IN ('props','shots','takes')"
            )
            tx.execute(
                "INSERT INTO props (name, states, position) VALUES (?, ?, 1)",
                (DEMO_PROP[0], json.dumps(DEMO_PROP[1], ensure_ascii=False)),
            )
            prop_id = tx.execute(
                "SELECT id FROM props WHERE name = ?", (DEMO_PROP[0],)
            ).fetchone()["id"]
            for position, title in enumerate(DEMO_SHOTS, start=1):
                tx.execute(
                    "INSERT INTO shots (title, position) VALUES (?, ?)",
                    (title, position),
                )
            shot_ids = [
                row["id"] for row in tx.execute("SELECT id FROM shots ORDER BY position")
            ]
            counters: dict[int, int] = {}
            for shot_index, label, pairs in DEMO_TAKES:
                counters[shot_index] = counters.get(shot_index, 0) + 1
                cursor = tx.execute(
                    "INSERT INTO takes (shot_id, label, position, locked) "
                    "VALUES (?, ?, ?, 0)",
                    (shot_ids[shot_index], label, counters[shot_index]),
                )
                for entry, exit_state in pairs:
                    tx.execute(
                        "INSERT INTO take_props "
                        "(take_id, prop_id, entry_state, exit_state) VALUES (?, ?, ?, ?)",
                        (cursor.lastrowid, prop_id, entry, exit_state),
                    )
        flash("已载入示例影片：杯子隔一个镜头后再次入画。", "ok")
        return redirect(url_for("index"))

    @app.post("/reset")
    def reset():
        with transaction() as tx:
            tx.execute("DELETE FROM take_props")
            tx.execute("DELETE FROM takes")
            tx.execute("DELETE FROM shots")
            tx.execute("DELETE FROM props")
            tx.execute(
                "DELETE FROM sqlite_sequence WHERE name IN ('props','shots','takes')"
            )
        flash("已清空全部数据。", "ok")
        return redirect(url_for("index"))

    with app.app_context():
        init_db()

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
