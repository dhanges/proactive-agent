"""Import-aware CALLS and IMPORTS edges in a real Neo4j graph, full scan and incremental."""
import os
import textwrap

import pytest

pytestmark = pytest.mark.integration


def write(root, rel, code):
    path = os.path.join(str(root), rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(textwrap.dedent(code))
    return path


@pytest.fixture
def repo(tmp_path):
    from crawler import clear_graph
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)  # makes it its own repo root
    write(root, "a.py", "def helper():\n    return 'a'\n")
    write(root, "b.py", "def helper():\n    return 'b'\n")
    write(root, "c.py", """
        from a import helper
        def run():
            return helper()
        def guess():
            return helper_unknown()
    """)
    write(root, "d.py", """
        def lonely():
            return helper()
        class A:
            def save(self):
                pass
            def run(self):
                self.save()
        class B:
            def save(self):
                pass
    """)
    yield str(root)
    clear_graph(str(root))


def calls(root):
    from db import get_driver
    with get_driver().session() as s:
        rows = s.run("""
            MATCH (a)-[:CALLS]->(b) WHERE a.file STARTS WITH $root
            RETURN a.file AS af, coalesce(a.class, '') AS ac, a.name AS an,
                   b.file AS bf, coalesce(b.class, '') AS bc, b.name AS bn
        """, root=root)
        return {(os.path.basename(r["af"]), r["ac"], r["an"],
                 os.path.basename(r["bf"]), r["bc"], r["bn"]) for r in rows}


def imports(root):
    from db import get_driver
    with get_driver().session() as s:
        rows = s.run("""
            MATCH (a:File)-[:IMPORTS]->(b:File) WHERE a.path STARTS WITH $root
            RETURN a.name AS a, b.name AS b
        """, root=root)
        return {(r["a"], r["b"]) for r in rows}


def test_scan_builds_import_aware_edges(repo):
    from crawler import crawl
    crawl(repo, generate_tests=False, analyse_complexity=False)
    edges = calls(repo)
    assert ("c.py", "", "run", "a.py", "", "helper") in edges
    assert not any(e[:3] == ("c.py", "", "run") and e[3] == "b.py" for e in edges)
    # ambiguous bare name, no import: no edge
    assert not any(e[:3] == ("d.py", "", "lonely") for e in edges)
    # self.save() -> A.save only
    assert ("d.py", "A", "run", "d.py", "A", "save") in edges
    assert ("d.py", "A", "run", "d.py", "B", "save") not in edges
    assert imports(repo) == {("c.py", "a.py")}


def test_incremental_updates_keep_edges_right(repo):
    from crawler import crawl
    from graph_writer import remove_file, update_file
    from parser import parse_file
    crawl(repo, generate_tests=False, analyse_complexity=False)

    # c.py switches its import to b: only c's edge moves
    write(repo, "c.py", "from b import helper\ndef run():\n    return helper()\n")
    update_file(parse_file(os.path.join(repo, "c.py")))
    edges = calls(repo)
    assert ("c.py", "", "run", "b.py", "", "helper") in edges
    assert ("c.py", "", "run", "a.py", "", "helper") not in edges
    assert imports(repo) == {("c.py", "b.py")}

    # deleting a.py makes b.helper globally unique: d.lonely now links to it
    os.remove(os.path.join(repo, "a.py"))
    remove_file(os.path.join(repo, "a.py"))
    assert ("d.py", "", "lonely", "b.py", "", "helper") in calls(repo)

    # a new file defining helper again makes the bare call ambiguous: edge dropped
    write(repo, "e.py", "def helper():\n    return 'e'\n")
    update_file(parse_file(os.path.join(repo, "e.py")))
    edges = calls(repo)
    assert not any(e[:3] == ("d.py", "", "lonely") for e in edges)
    assert ("c.py", "", "run", "b.py", "", "helper") in edges  # imported: unaffected


def test_zombie_check_uses_the_graph_imports(repo):
    from fastapi.testclient import TestClient

    import api
    from crawler import crawl
    write(repo, "uses.py", "import yaml\nfrom requests import get\n")
    with open(os.path.join(repo, "requirements.txt"), "w") as f:
        f.write("PyYAML\nrequests>=2\nunused-pkg==1.0\n")
    crawl(repo, generate_tests=False, analyse_complexity=False)
    os.remove(os.path.join(repo, "uses.py"))  # only the graph still knows these imports
    body = TestClient(api.app).get("/api/analysis/zombies", params={"path": repo}).json()
    assert "requests" in body["imported"]
    assert "unused_pkg" in body["zombies"] and "requests" not in body["zombies"]


def test_decorated_definitions_are_nodes_and_not_dead_code(repo):
    from fastapi.testclient import TestClient

    import api
    from crawler import crawl
    from db import get_driver
    write(repo, "routes.py", """
        class App:
            def get(self, path):
                return lambda f: f
        app = App()

        @app.get("/items")
        def list_items():
            return []

        def never_called():
            return 1
    """)
    crawl(repo, generate_tests=False, analyse_complexity=False)
    with get_driver().session() as s:
        row = s.run("MATCH (f:Function {name: 'list_items'}) WHERE f.file STARTS WITH $r "
                    "RETURN f.decorators AS d", r=repo).single()
    assert row["d"] == ["app.get"]
    body = TestClient(api.app).get("/api/analysis/dead-code", params={"path": repo}).json()
    names = {r["name"] for r in body["data"]}
    assert "never_called" in names and "list_items" not in names


def test_files_from_an_older_parser_are_rewritten_once(repo):
    from crawler import crawl
    from db import get_driver
    from graph_writer import update_file
    from parser import parse_file
    crawl(repo, generate_tests=False, analyse_complexity=False)
    path = os.path.join(repo, "a.py")
    with get_driver().session() as s:
        s.run("MATCH (f:File {path: $p}) SET f.graph_version = 2", p=path)
    assert update_file(parse_file(path))["skipped"] is False
    assert update_file(parse_file(path))["skipped"] is True
