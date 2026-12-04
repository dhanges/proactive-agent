"""
Code-graph size for FastAPI at a pinned commit, measured with this repo's own
parser and graph writer.

    python scripts/graph_stats.py [--dest /tmp/fastapi-0f7b6fd] [--out bench/results/graph_stats.json]

1. Clones FastAPI into --dest (if it isn't there) and checks out COMMIT.
2. Runs `cli.py scan <dest> --graph-only --full` (no LLM calls; --full clears
   that path's old graph first, so the counts come from this parser alone).
3. Counts nodes by label and edges by type with Cypher, for the whole clone
   and for the fastapi/ package only, and writes them as JSON.

Needs Neo4j (e.g. `make up`) and network access for the first clone.
"""
import argparse
import json
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

REPO_URL = "https://github.com/fastapi/fastapi.git"
COMMIT = "0f7b6fd"
DEFAULT_DEST = f"/tmp/fastapi-{COMMIT}"
DEFAULT_OUT = os.path.join(ROOT, "bench", "results", "graph_stats.json")

# A node is in a scope when its file (File.path, or .file on the others) is
# under the scope's prefix; an edge is counted when both of its ends are.
_IN_SCOPE = "coalesce({v}.path, {v}.file) STARTS WITH $prefix"

NODES = f"""
    MATCH (n) WHERE {_IN_SCOPE.format(v='n')}
    RETURN labels(n)[0] AS label, count(*) AS n ORDER BY label
"""
EDGES = f"""
    MATCH (a)-[r]->(b)
    WHERE {_IN_SCOPE.format(v='a')} AND {_IN_SCOPE.format(v='b')}
    RETURN type(r) AS type, count(*) AS n ORDER BY type
"""
CALLS_CROSS_FILE = f"""
    MATCH (a)-[:CALLS]->(b)
    WHERE {_IN_SCOPE.format(v='a')} AND {_IN_SCOPE.format(v='b')} AND a.file <> b.file
    RETURN count(*) AS n
"""
CALLS_TO_INIT = f"""
    MATCH (a)-[:CALLS]->(b {{name: '__init__'}})
    WHERE {_IN_SCOPE.format(v='a')} AND {_IN_SCOPE.format(v='b')}
    RETURN count(*) AS n
"""

DEFINITIONS = {
    "node_rule": "a node is in a scope when its file path starts with the scope prefix",
    "edge_rule": "an edge is counted in a scope when both of its ends are in the scope",
    "excluded_files": "test_*.py / *_test.py, generated_tests/, dot-dirs, venvs, caches "
                      "and anything in the clone's .gitignore are not parsed (ignore.py)",
    "nodes": "File, Class, Function, Method: top-level functions and class methods only",
}


def scopes(dest: str) -> dict:
    dest = dest.rstrip("/")
    return {"whole_repo": dest + "/", "fastapi_package": dest + "/fastapi/"}


def ensure_clone(dest: str, commit: str = COMMIT) -> str:
    """Clone (once) and check out `commit`; returns the full commit hash."""
    if not os.path.isdir(os.path.join(dest, ".git")):
        subprocess.run(["git", "clone", "--quiet", REPO_URL, dest], check=True)
    subprocess.run(["git", "-C", dest, "checkout", "--quiet", "--detach", commit], check=True)
    return subprocess.run(["git", "-C", dest, "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()


def run_scan(dest: str) -> float:
    """`cli.py scan --graph-only --full` on the clone; returns wall-clock seconds."""
    start = time.perf_counter()
    subprocess.run([sys.executable, os.path.join(ROOT, "cli.py"), "scan", dest,
                    "--graph-only", "--full"], cwd=ROOT, check=True)
    return time.perf_counter() - start


def count_scope(session, prefix: str) -> dict:
    return {
        "nodes": {r["label"]: r["n"] for r in session.run(NODES, prefix=prefix)},
        "edges": {r["type"]: r["n"] for r in session.run(EDGES, prefix=prefix)},
        "calls_cross_file": session.run(CALLS_CROSS_FILE, prefix=prefix).single()["n"],
        "calls_to_init": session.run(CALLS_TO_INIT, prefix=prefix).single()["n"],
    }


def build_report(counts: dict, repo_url: str, commit: str, path: str,
                 scan_seconds: float, graph_version: int) -> dict:
    from datetime import datetime, timezone
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": {"repo_url": repo_url, "commit": commit, "path": path},
        "scan": {"command": "cli.py scan <path> --graph-only --full",
                 "seconds": round(scan_seconds, 2), "graph_version": graph_version},
        "definitions": DEFINITIONS,
        "scopes": {name: {**c, "total_nodes": sum(c["nodes"].values()),
                          "total_edges": sum(c["edges"].values())}
                   for name, c in counts.items()},
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dest", default=DEFAULT_DEST)
    ap.add_argument("--out", default=DEFAULT_OUT)
    args = ap.parse_args(argv)
    dest = os.path.realpath(args.dest)

    commit = ensure_clone(dest)
    seconds = run_scan(dest)

    from db import get_driver
    from graph_writer import GRAPH_VERSION
    with get_driver().session() as session:
        counts = {name: count_scope(session, prefix) for name, prefix in scopes(dest).items()}
    report = build_report(counts, REPO_URL, commit, dest, seconds, GRAPH_VERSION)

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w") as f:
        json.dump(report, f, indent=2, sort_keys=True)
        f.write("\n")

    print(f"\nFastAPI {commit[:7]}  (scan {seconds:.1f}s, graph_version {GRAPH_VERSION})")
    for name, s in report["scopes"].items():
        print(f"  {name:<16} nodes {s['total_nodes']:>5}  {s['nodes']}")
        print(f"  {'':<16} edges {s['total_edges']:>5}  {s['edges']}")
        print(f"  {'':<16} CALLS cross-file {s['calls_cross_file']}, "
              f"to __init__ {s['calls_to_init']}")
    print(f"Written: {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
