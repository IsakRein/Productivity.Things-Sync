"""One-off migration (2026-12-13): Things projects and areas -> nested tags.

Isak's projects (pm paths like ``Projects/Flow``) used to be Things areas
(root category) holding projects (the sub-path). From now on each path is a
tag, nested the same way: tag ``Projects`` with tag ``Flow`` inside it. Todos
keep their scheduling (Today, Someday, dates, repeats); only the container
changes:

* a todo in an open project loses its project/heading/area and gains the
  project's tag (``Flow``);
* a todo filed straight in an area loses the area and gains the root tag
  (``Projects``);
* each open project, now empty, is tagged and completed (it lands in the
  Logbook, recoverable);
* already-logged and trashed projects keep their todos but lose their area
  and gain the root tag, so no entity is left pointing at a deleted area;
* finally the areas are deleted (areas have no Trash).

Logbook todos move too, so filtering by a tag shows a project's history.

    uv run python migrations/2026-12-13-projects-to-tags.py            # plan only
    uv run python migrations/2026-12-13-projects-to-tags.py --apply    # write

Before writing, the prior properties of every touched entity are saved next
to this file (``*-backup.json``).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from things_cli import sync
from things_cli.models import Status

BATCH = 40


def main() -> int:
    apply = "--apply" in sys.argv
    state, client = sync.fetch_state()

    tag_by_path = {state.tag_path(u): u for u in state.tags}
    new_tags: list[tuple[str, str, str | None]] = []  # (path, uuid, parent uuid)
    tag_changes: list[dict] = []                      # their create commits, parents first
    next_ix = state.next_tag_index()

    def ensure_tag(path: str) -> str:
        nonlocal next_ix
        if path in tag_by_path:
            return tag_by_path[path]
        parent_path, _, title = path.rpartition("/")
        parent = ensure_tag(parent_path) if parent_path else None
        clash = [u for u, t in state.tags.items() if t.title == title]
        clash += [u for p, u, _ in new_tags if p.rpartition("/")[2] == title]
        if clash:
            raise SystemExit(f"tag title {title!r} for {path} is already taken")
        uuid, change = sync.build_create_tag(title, parent_id=parent, index=next_ix)
        tag_changes.append(change)
        next_ix += 1
        tag_by_path[path] = uuid
        new_tags.append((path, uuid, parent))
        return uuid

    area_title = {u: a.title for u, a in state.areas.items()}
    migrating = {
        p.id for p in state.projects.values()
        if p.status == Status.OPEN and not p.trashed and p.area_id
    }
    someday_projects = {
        u for u in migrating if state.raw[u]["p"].get("st") == sync.StartBucket.SOMEDAY.value
    }
    if someday_projects:
        names = ", ".join(state.projects[u].title for u in someday_projects)
        raise SystemExit(f"someday projects need a decision first: {names}")

    def project_path(pid: str) -> str:
        p = state.projects[pid]
        return f"{area_title[p.area_id]}/{p.title}"

    updates: dict[str, dict] = {}   # uuid -> props patch
    notes: dict[str, int] = {}

    def patch(uuid: str, add_tag: str | None, **fields) -> None:
        props = dict(fields)
        if add_tag:
            have = list(state.raw[uuid]["p"].get("tg") or [])
            if add_tag not in have:
                props["tg"] = have + [add_tag]
        updates[uuid] = props

    for uuid, obj in state.raw.items():
        if obj.get("k") != "task":
            continue
        p = obj.get("p") or {}
        tp = int(p.get("tp") or 0)
        raw_area = sync._first(p.get("ar"))
        if tp == sync.TYPE_PROJECT:
            if uuid in migrating:
                patch(uuid, ensure_tag(project_path(uuid)), ar=[],
                      ss=sync._INT_BY_STATUS[Status.COMPLETED], sp=sync.now_ts())
                notes["open projects completed"] = notes.get("open projects completed", 0) + 1
            elif raw_area:
                root = area_title.get(raw_area)
                patch(uuid, ensure_tag(root) if root else None, ar=[])
                notes["logged/trashed projects unfiled"] = notes.get("logged/trashed projects unfiled", 0) + 1
        elif tp == sync.TYPE_HEADING:
            if raw_area:
                patch(uuid, None, ar=[])
        elif tp == sync.TYPE_TODO:
            todo = state.todos.get(uuid)
            if todo is None:
                continue
            if todo.project_id in migrating:
                patch(uuid, ensure_tag(project_path(todo.project_id)), pr=[], agr=[], ar=[])
                key = "todos moved out of projects" + (" (logbook/trash)" if todo.status != Status.OPEN or todo.trashed else "")
                notes[key] = notes.get(key, 0) + 1
                if todo.start == sync.StartBucket.INBOX and todo.status == Status.OPEN and not todo.trashed:
                    notes["!! open inbox-state todos that will surface in Inbox"] = notes.get("!! open inbox-state todos that will surface in Inbox", 0) + 1
            elif todo.project_id:
                if raw_area:
                    patch(uuid, None, ar=[])
            elif raw_area:
                root = area_title.get(raw_area)
                patch(uuid, ensure_tag(root) if root else None, ar=[])
                key = "todos moved out of areas" + (" (logbook/trash)" if todo.status != Status.OPEN or todo.trashed else "")
                notes[key] = notes.get(key, 0) + 1

    # Every area also gets its root tag, even an empty one, so the tree is whole.
    for title in area_title.values():
        ensure_tag(title)

    print(f"new tags ({len(new_tags)}):")
    for path, _, _ in sorted(new_tags):
        print(f"  {path}")
    print("changes:")
    for k, v in sorted(notes.items()):
        print(f"  {v:4d}  {k}")
    print(f"  {len(updates):4d}  entities patched in total")
    print(f"  {len(state.areas):4d}  areas deleted afterwards: {', '.join(sorted(area_title.values()))}")

    if not apply:
        print("\nplan only — pass --apply to write")
        return 0

    backup = Path(__file__).with_name(Path(__file__).stem + "-backup.json")
    backup.write_text(json.dumps({
        "areas": {u: state.raw[u] for u in state.areas},
        "entities": {u: state.raw[u] for u in updates},
        "new_tags": new_tags,
    }, indent=1, default=str))
    print(f"\nbackup -> {backup}")

    def push(changes: dict) -> None:
        state.head_index = sync.commit(client, state, changes)

    # 1. tags (parents first: new_tags is in creation order, parents before children)
    for change in tag_changes:
        push(change)
    print(f"created {len(new_tags)} tags")

    # 2. entities, in batches
    items = list(updates.items())
    for i in range(0, len(items), BATCH):
        changes = {}
        for uuid, props in items[i:i + BATCH]:
            props = {**props, "md": sync.now_ts()}
            for k in ("tg", "pr", "agr", "ar"):
                if k in props:
                    props[k] = [sync.base58.validate(x) for x in props[k]]
            changes[uuid] = {"t": sync.OP_UPDATE, "e": state.entity_of(uuid), "p": props}
        push(changes)
        print(f"patched {min(i + BATCH, len(items))}/{len(items)}")

    # 3. areas, now unreferenced
    push(sync.build_delete_many((u, state.entity_of(u)) for u in state.areas))
    print(f"deleted {len(state.areas)} areas")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
