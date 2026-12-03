import os
from db import get_driver
from ignore import is_test_file


def _entity_rows(parsed_data):
    """Flatten functions and methods into rows keyed by (label, class, name)."""
    rows = []
    for fn in parsed_data["functions"]:
        rows.append({"label": "Function", "class": None, **fn})
    for cls in parsed_data["classes"]:
        for m in cls["methods"]:
            rows.append({"label": "Method", "class": cls["name"], **m})
    return rows


def _key(label, class_name, name):
    return f"{label}:{class_name or ''}:{name}"


def _update_file_tx(tx, parsed_data):
    fp = parsed_data["filepath"]
    rows = _entity_rows(parsed_data)
    for r in rows:
        r["key"] = _key(r["label"], r["class"], r["name"])

    old_hashes = {
        _key(r["label"], r["cls"], r["name"]): r["body_hash"]
        for r in tx.run("""
            MATCH (n) WHERE n.file = $fp AND (n:Function OR n:Method)
            RETURN labels(n)[0] AS label, n.class AS cls,
                   n.name AS name, n.body_hash AS body_hash
        """, fp=fp)
    }

    # nodes — complexity and is_buggy are only reset when the body changed,
    # so unchanged functions keep their analysis between saves
    tx.run("""
        MERGE (f:File {path: $fp})
        SET f.name = $name, f.hash = $hash, f.language = 'python'
    """, fp=fp, name=os.path.basename(fp), hash=parsed_data["hash"])

    tx.run("""
        UNWIND $classes AS c
        MERGE (n:Class {name: c.name, file: $fp})
        SET n.start_line = c.start_line, n.end_line = c.end_line,
            n.superclasses = c.superclasses
    """, fp=fp, classes=parsed_data["classes"])

    for label, extra_key in (("Function", ""), ("Method", ", class: r.class")):
        tx.run(f"""
            UNWIND $rows AS r
            MERGE (n:{label} {{name: r.name, file: $fp{extra_key}}})
            WITH n, r, coalesce(n.body_hash, '') <> r.body_hash AS changed
            SET n.complexity       = CASE WHEN changed THEN 'unknown' ELSE n.complexity END,
                n.complexity_score = CASE WHEN changed THEN null ELSE n.complexity_score END,
                n.is_buggy         = CASE WHEN changed THEN false ELSE coalesce(n.is_buggy, false) END,
                n.start_line = r.start_line, n.end_line = r.end_line,
                n.params = r.params, n.calls = r.calls,
                n.body_hash = r.body_hash
        """, fp=fp, rows=[r for r in rows if r["label"] == label])

    # stale nodes — keyed by label+class+name so a method and a function
    # with the same name don't shadow each other
    current_keys = [r["key"] for r in rows]
    tx.run("""
        MATCH (n) WHERE n.file = $fp AND (n:Function OR n:Method)
        AND NOT (labels(n)[0] + ':' + coalesce(n.class, '') + ':' + n.name) IN $keys
        DETACH DELETE n
    """, fp=fp, keys=current_keys)
    tx.run("""
        MATCH (n:Class) WHERE n.file = $fp AND NOT n.name IN $names
        DETACH DELETE n
    """, fp=fp, names=[c["name"] for c in parsed_data["classes"]])

    # outgoing edges: drop and rebuild from the fresh parse
    tx.run("""
        MATCH (n)-[e:CALLS|INHERITS|HAS_MEMBER]->()
        WHERE n.file = $fp DELETE e
    """, fp=fp)
    tx.run("""
        MATCH (:File {path: $fp})-[e:CONTAINS]->() DELETE e
    """, fp=fp)

    tx.run("""
        MATCH (f:File {path: $fp})
        MATCH (e) WHERE e.file = $fp AND (e:Function OR e:Class)
        MERGE (f)-[:CONTAINS]->(e)
    """, fp=fp)
    tx.run("""
        MATCH (c:Class {file: $fp})
        MATCH (m:Method {file: $fp}) WHERE m.class = c.name
        MERGE (c)-[:HAS_MEMBER]->(m)
    """, fp=fp)
    tx.run("""
        MATCH (child:Class {file: $fp})
        UNWIND coalesce(child.superclasses, []) AS parent_name
        MATCH (parent:Class {name: parent_name})
        MERGE (child)-[:INHERITS]->(parent)
    """, fp=fp)
    tx.run("""
        MATCH (caller) WHERE caller.file = $fp AND (caller:Function OR caller:Method)
        UNWIND coalesce(caller.calls, []) AS callee_name
        MATCH (callee) WHERE callee.name = callee_name
        AND (callee:Function OR callee:Method)
        MERGE (caller)-[:CALLS]->(callee)
    """, fp=fp)

    # incoming edges: callers/subclasses in OTHER files that reference a
    # name defined here pick up the edge without re-parsing those files
    tx.run("""
        MATCH (callee) WHERE callee.file = $fp AND (callee:Function OR callee:Method)
        MATCH (caller) WHERE caller.file <> $fp
        AND (caller:Function OR caller:Method)
        AND callee.name IN coalesce(caller.calls, [])
        MERGE (caller)-[:CALLS]->(callee)
    """, fp=fp)
    tx.run("""
        MATCH (parent:Class {file: $fp})
        MATCH (child:Class) WHERE child.file <> $fp
        AND parent.name IN coalesce(child.superclasses, [])
        MERGE (child)-[:INHERITS]->(parent)
    """, fp=fp)

    changed = [r["name"] for r in rows
               if old_hashes.get(r["key"]) != r["body_hash"]]
    removed = [k.split(":", 2)[2] for k in old_hashes if k not in current_keys]
    return changed, removed


def get_file_hash(filepath: str):
    with get_driver().session() as session:
        row = session.run("MATCH (f:File {path: $fp}) RETURN f.hash AS hash",
                          fp=filepath).single()
        return row["hash"] if row else None


def update_file(parsed_data) -> dict:
    """
    Incrementally sync one parsed file into the graph in a single
    transaction: upsert nodes, delete stale ones, rebuild this file's
    outgoing edges and re-link incoming edges from other files.

    Returns {"skipped": bool, "changed": [names], "removed": [names]}.
    "changed" lists functions/methods whose semantic body_hash differs,
    so comment- or formatting-only edits produce an empty list.
    """
    filepath = parsed_data["filepath"]
    if "generated_tests" in filepath.split(os.sep) or is_test_file(filepath):
        return {"skipped": True, "changed": [], "removed": []}
    if parsed_data["error"]:
        print(f"  Skipping {filepath} — parse error: {parsed_data['error']}")
        return {"skipped": True, "changed": [], "removed": []}

    if parsed_data["hash"] and parsed_data["hash"] == get_file_hash(filepath):
        return {"skipped": True, "changed": [], "removed": []}

    with get_driver().session() as session:
        changed, removed = session.execute_write(_update_file_tx, parsed_data)

    print(f"  Written: {filepath} — {len(parsed_data['classes'])} classes, "
          f"{len(parsed_data['functions'])} functions, "
          f"{len(changed)} changed, {len(removed)} removed")
    return {"skipped": False, "changed": changed, "removed": removed}


def remove_file(filepath: str):
    """Remove a deleted file and everything it defined from the graph."""
    with get_driver().session() as session:
        session.run("""
            MATCH (n) WHERE n.file = $fp OR (n:File AND n.path = $fp)
            DETACH DELETE n
        """, fp=filepath)
    print(f"  Removed from graph: {filepath}")


def remove_missing_files(directory: str, present: list):
    """Drop File nodes under directory whose file no longer exists on disk."""
    with get_driver().session() as session:
        rows = session.run("""
            MATCH (f:File) WHERE f.path STARTS WITH $dir RETURN f.path AS path
        """, dir=directory)
        missing = {r["path"] for r in rows} - set(present)
    for path in missing:
        remove_file(path)
    return missing
