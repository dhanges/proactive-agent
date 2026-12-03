import json
import os
from db import get_driver
from ignore import is_test_file
from resolver import Index, decode_ref, encode_ref, repo_root


def _entity_rows(parsed_data):
    """Flatten functions and methods into rows keyed by (label, class, name)."""
    rows = []
    for fn in parsed_data["functions"]:
        rows.append({"label": "Function", "class": None, **fn})
    for cls in parsed_data["classes"]:
        for m in cls["methods"]:
            rows.append({"label": "Method", "class": cls["name"], **m})
    for r in rows:
        r["call_refs"] = [encode_ref(c) for c in r.get("call_refs", [])]
    return rows


def _key(label, class_name, name):
    return f"{label}:{class_name or ''}:{name}"


def _update_file_tx(tx, parsed_data, root, link=True):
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

    old_classes = {r["name"] for r in tx.run(
        "MATCH (c:Class {file: $fp}) RETURN c.name AS name", fp=fp)}

    # nodes — complexity and is_buggy are only reset when the body changed,
    # so unchanged functions keep their analysis between saves
    tx.run("""
        MERGE (f:File {path: $fp})
        SET f.name = $name, f.hash = $hash, f.language = 'python', f.root = $root,
            f.graph_version = $version,
            f.imports_json = $imports, f.imported_modules = $modules
    """, fp=fp, name=os.path.basename(fp), hash=parsed_data["hash"], root=root,
         version=GRAPH_VERSION,
         imports=json.dumps(parsed_data.get("imports", [])),
         modules=parsed_data.get("imported_modules", []))

    tx.run("""
        UNWIND $classes AS c
        MERGE (n:Class {name: c.name, file: $fp})
        SET n.start_line = c.start_line, n.end_line = c.end_line,
            n.superclasses = c.superclasses, n.decorators = c.decorators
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
                n.params = r.params, n.calls = r.calls, n.call_refs = r.call_refs,
                n.decorators = r.decorators,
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

    # outgoing edges: drop and rebuild from the fresh parse (CALLS and
    # IMPORTS are rebuilt by _relink_tx, which also re-resolves other files)
    tx.run("""
        MATCH (n)-[e:CALLS|INHERITS|HAS_MEMBER]->()
        WHERE n.file = $fp DELETE e
    """, fp=fp)
    tx.run("""
        MATCH (:File {path: $fp})-[e:CONTAINS|IMPORTS]->() DELETE e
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
        MATCH (parent:Class {file: $fp})
        MATCH (child:Class) WHERE child.file <> $fp
        AND parent.name IN coalesce(child.superclasses, [])
        MERGE (child)-[:INHERITS]->(parent)
    """, fp=fp)

    names = ({r["name"] for r in rows} | {c["name"] for c in parsed_data["classes"]}
             | {k.split(":", 2)[2] for k in old_hashes} | old_classes)
    if link:
        _relink_tx(tx, root, [fp], names)

    changed = [r["name"] for r in rows
               if old_hashes.get(r["key"]) != r["body_hash"]]
    removed = [k.split(":", 2)[2] for k in old_hashes if k not in current_keys]
    return changed, removed


# bump when the parser or node schema changes, so unchanged files are
# rewritten once on the next scan (2: imports and call refs, 3: decorators)
GRAPH_VERSION = 3

_indexes_ready = False


def ensure_indexes():
    """Lookup indexes the per-file sync and call resolution rely on (idempotent)."""
    global _indexes_ready
    if _indexes_ready:
        return
    with get_driver().session() as session:
        for label, props in (("Function", "n.file, n.name"), ("Method", "n.file, n.name"),
                             ("Class", "n.file, n.name"), ("File", "n.path"),
                             ("File", "n.root")):
            name = f"pa_{label.lower()}_{props.replace('n.', '').replace(', ', '_')}"
            session.run(f"CREATE INDEX {name} IF NOT EXISTS FOR (n:{label}) ON ({props})")
    _indexes_ready = True


def _load_index(tx, root) -> Index:
    """Definitions, imports and calls of every file under one repo root."""
    files = {r["path"]: r["imports"] for r in tx.run("""
        MATCH (f:File {root: $root}) RETURN f.path AS path, f.imports_json AS imports
    """, root=root)}
    entities = {p: {"functions": [], "classes": {}, "refs": {}} for p in files}
    rows = tx.run("""
        MATCH (n) WHERE n.file IN $paths AND (n:Function OR n:Method OR n:Class)
        RETURN labels(n)[0] AS label, n.file AS file, n.class AS cls, n.name AS name,
               n.superclasses AS superclasses, n.call_refs AS refs
    """, paths=list(files))
    for r in rows:
        e = entities[r["file"]]
        if r["label"] == "Class":
            e["classes"].setdefault(r["name"], {"methods": [], "superclasses": []})
            e["classes"][r["name"]]["superclasses"] = r["superclasses"] or []
            continue
        if r["label"] == "Function":
            e["functions"].append(r["name"])
        else:
            e["classes"].setdefault(r["cls"], {"methods": [], "superclasses": []})
            e["classes"][r["cls"]]["methods"].append(r["name"])
        e["refs"][(r["cls"], r["name"])] = [decode_ref(x) for x in r["refs"] or []]
    index = Index()
    for path, imports in files.items():
        e = entities[path]
        index.add_file(path, e["functions"], e["classes"],
                       json.loads(imports) if imports else [], e["refs"])
    return index


def _relink_tx(tx, root, changed_files, touched_names=None):
    """
    Rebuild CALLS and IMPORTS for every caller whose resolution can change:
    callers in the changed files, in files importing them (directly or via
    re-exports), and anywhere that calls a name defined in them before or
    after the change (a new or removed definition can make a name unique or
    ambiguous). touched_names=None re-resolves the whole root.
    """
    index = _load_index(tx, root)
    changed = set(changed_files)
    files = changed | index.importers_of(changed & set(index.files))
    callers = []
    for path, info in index.files.items():
        for (cls, name), refs in info.call_refs.items():
            if (touched_names is None or path in files
                    or any(r["name"] in touched_names for r in refs)):
                callers.append((path, cls, name, refs))
    if touched_names is None:
        files = set(index.files)

    # a caller with no class is a Function, otherwise a Method
    keys = [{"file": p, "cls": c or "", "name": n} for p, c, n, _ in callers]
    for label in ("Function", "Method"):
        tx.run(f"""
            UNWIND $keys AS k
            MATCH (a:{label} {{file: k.file, name: k.name}})-[e:CALLS]->()
            WHERE coalesce(a.class, '') = k.cls
            DELETE e
        """, keys=[k for k in keys if bool(k["cls"]) == (label == "Method")])
    edges = []
    for path, cls, name, refs in callers:
        for ref in refs:
            for label, tfile, tcls, tname in index.resolve_call(path, cls, ref):
                edges.append({"label": "Method" if cls else "Function", "file": path,
                              "cls": cls or "", "name": name, "tlabel": label,
                              "tfile": tfile, "tcls": tcls or "", "tname": tname})
    for label in ("Function", "Method"):
        for tlabel in ("Function", "Method"):
            tx.run(f"""
                UNWIND $edges AS e
                MATCH (a:{label} {{file: e.file, name: e.name}})
                WHERE coalesce(a.class, '') = e.cls
                MATCH (b:{tlabel} {{file: e.tfile, name: e.tname}})
                WHERE coalesce(b.class, '') = e.tcls
                MERGE (a)-[:CALLS]->(b)
            """, edges=[e for e in edges if e["label"] == label and e["tlabel"] == tlabel])

    tx.run("""
        UNWIND $paths AS p
        MATCH (:File {path: p})-[e:IMPORTS]->() DELETE e
    """, paths=sorted(files))
    pairs = [{"a": p, "b": t} for p in sorted(files) if p in index.files
             for t in sorted(index.import_targets(p))]
    tx.run("""
        UNWIND $pairs AS x
        MATCH (a:File {path: x.a}), (b:File {path: x.b})
        MERGE (a)-[:IMPORTS]->(b)
    """, pairs=pairs)
    return {"callers": len(callers), "calls": len(edges), "imports": len(pairs)}


def relink(root, changed_files=None):
    """
    Re-resolve CALLS and IMPORTS under a repo root after a batch of updates
    written with link=False (a scan). changed_files=None re-resolves everything.
    """
    ensure_indexes()
    with get_driver().session() as session:
        if changed_files is None:
            return session.execute_write(_relink_tx, root, [], None)
        names = _defined_names(session, changed_files)
        return session.execute_write(_relink_tx, root, list(changed_files), names)


def _defined_names(session, files):
    return {r["name"] for r in session.run("""
        MATCH (n) WHERE n.file IN $files AND (n:Function OR n:Method OR n:Class)
        RETURN DISTINCT n.name AS name
    """, files=list(files))}


def _root_for(filepath: str) -> str:
    """The root recorded for this file (or an enclosing scanned folder), else repo_root."""
    with get_driver().session() as session:
        row = session.run("""
            MATCH (f:File) WHERE f.root IS NOT NULL
              AND (f.path = $fp OR $fp STARTS WITH f.root + '/')
            RETURN f.root AS root ORDER BY (f.path = $fp) DESC, size(f.root) DESC LIMIT 1
        """, fp=filepath).single()
    return row["root"] if row else repo_root(filepath)


def get_file_hash(filepath: str):
    """The stored hash, or None when the file was written by an older parser
    (graph_version below GRAPH_VERSION), so it gets rewritten once."""
    with get_driver().session() as session:
        row = session.run("""
            MATCH (f:File {path: $fp})
            RETURN f.hash AS hash, coalesce(f.graph_version, 0) >= $version AS current
        """, fp=filepath, version=GRAPH_VERSION).single()
        return row["hash"] if row and row["current"] else None


def update_file(parsed_data, root: str = None, link: bool = True) -> dict:
    """
    Incrementally sync one parsed file into the graph in a single
    transaction: upsert nodes, delete stale ones, rebuild this file's
    outgoing edges and re-link incoming edges from other files.

    Returns {"skipped": bool, "changed": [names], "removed": [names]}.
    "changed" lists functions/methods whose semantic body_hash differs,
    so comment- or formatting-only edits produce an empty list.

    root: the repository the file belongs to (calls resolve within it);
    defaults to the root already recorded for it. link=False skips call
    resolution so a scan can write every file first and call relink() once.
    """
    filepath = parsed_data["filepath"]
    if "generated_tests" in filepath.split(os.sep) or is_test_file(filepath):
        return {"skipped": True, "changed": [], "removed": []}
    if parsed_data["error"]:
        print(f"  Skipping {filepath} — parse error: {parsed_data['error']}")
        return {"skipped": True, "changed": [], "removed": []}

    if parsed_data["hash"] and parsed_data["hash"] == get_file_hash(filepath):
        return {"skipped": True, "changed": [], "removed": []}

    ensure_indexes()
    root = root or _root_for(filepath)
    with get_driver().session() as session:
        changed, removed = session.execute_write(_update_file_tx, parsed_data, root, link)

    print(f"  Written: {filepath} — {len(parsed_data['classes'])} classes, "
          f"{len(parsed_data['functions'])} functions, "
          f"{len(changed)} changed, {len(removed)} removed")
    return {"skipped": False, "changed": changed, "removed": removed}


def remove_file(filepath: str):
    """
    Remove a deleted file and everything it defined from the graph, then
    re-resolve calls that may now point elsewhere (e.g. a name that was
    ambiguous is now unique).
    """
    with get_driver().session() as session:
        row = session.run("MATCH (f:File {path: $fp}) RETURN f.root AS root",
                          fp=filepath).single()
        names = _defined_names(session, [filepath])
        importers = [r["path"] for r in session.run("""
            MATCH (g:File)-[:IMPORTS]->(:File {path: $fp}) RETURN g.path AS path
        """, fp=filepath)]
        session.run("""
            MATCH (n) WHERE n.file = $fp OR (n:File AND n.path = $fp)
            DETACH DELETE n
        """, fp=filepath)
        if row and row["root"]:
            session.execute_write(_relink_tx, row["root"], importers, names)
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
