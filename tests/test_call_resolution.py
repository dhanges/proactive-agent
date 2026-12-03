"""Import-aware call resolution (resolver.py) and the parser data it needs."""
import os
import textwrap

import pytest

from parser import parse_file
from resolver import Index


def write(root, rel, code):
    path = os.path.join(str(root), rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(textwrap.dedent(code))
    return path


def index_of(root):
    paths = []
    for dirpath, _, names in os.walk(str(root)):
        paths += [os.path.join(dirpath, n) for n in names if n.endswith(".py")]
    return Index.from_parsed([parse_file(p) for p in sorted(paths)])


def calls_from(index, path, name, cls=None):
    """Resolved targets of every call in one function, as (label, file basename, class, name)."""
    info = index.files[path]
    refs = info.call_refs[(cls, name)]
    out = []
    for ref in refs:
        for label, file, klass, target in index.resolve_call(path, cls, ref):
            out.append((label, os.path.relpath(file, os.path.dirname(path)), klass, target))
    return out


# ── parser ───────────────────────────────────────────────────────────────

def test_parser_emits_structured_imports(tmp_path):
    path = write(tmp_path, "m.py", """
        import os, a.b as c
        import x.y
        from .sib import f as g, h
        from .. import up
        from pkg import *
        def run():
            import late
    """)
    imports = parse_file(path)["imports"]
    assert {"kind": "import", "module": "os", "alias": None, "level": 0} in imports
    assert {"kind": "import", "module": "a.b", "alias": "c", "level": 0} in imports
    assert {"kind": "import", "module": "x.y", "alias": None, "level": 0} in imports
    assert {"kind": "from", "module": "sib", "level": 1,
            "names": [{"name": "f", "alias": "g"}, {"name": "h", "alias": None}]} in imports
    assert {"kind": "from", "module": "", "level": 2,
            "names": [{"name": "up", "alias": None}]} in imports
    assert {"kind": "from", "module": "pkg", "level": 0,
            "names": [{"name": "*", "alias": None}]} in imports
    # imports inside functions count too (common for optional dependencies)
    assert {"kind": "import", "module": "late", "alias": None, "level": 0} in imports


def test_parser_lists_top_level_imported_modules(tmp_path):
    path = write(tmp_path, "m.py", """
        import os.path
        from requests import get
        from . import sibling
        import yaml as y
    """)
    assert parse_file(path)["imported_modules"] == ["os", "requests", "yaml"]


def test_parser_records_call_receivers(tmp_path):
    path = write(tmp_path, "m.py", """
        class K(Base):
            def m(self):
                helper()
                self.other()
                mod.fn()
                pkg.sub.fn2()
                super().__init__()
                make().go()
    """)
    method = parse_file(path)["classes"][0]["methods"][0]
    assert method["call_refs"] == [
        {"name": "helper", "receiver": ""},
        {"name": "other", "receiver": "self"},
        {"name": "fn", "receiver": "mod"},
        {"name": "fn2", "receiver": "pkg.sub"},
        {"name": "__init__", "receiver": "super()"},
        {"name": "go", "receiver": "?"},
    ]
    # the bare names stay for anything that reads n.calls
    assert method["calls"] == ["helper", "other", "fn", "fn2", "__init__", "go"]


# ── acceptance criteria ──────────────────────────────────────────────────

@pytest.fixture
def two_helpers(tmp_path):
    write(tmp_path, "a.py", "def helper():\n    return 'a'\n")
    write(tmp_path, "b.py", "def helper():\n    return 'b'\n")
    return tmp_path


def test_imported_name_links_only_to_the_imported_definition(two_helpers):
    c = write(two_helpers, "c.py", """
        from a import helper
        def run():
            return helper()
    """)
    assert calls_from(index_of(two_helpers), c, "run") == [("Function", "a.py", None, "helper")]


def test_import_alias_and_module_attribute_resolve(two_helpers):
    c = write(two_helpers, "c.py", """
        import b
        from a import helper as h
        def run():
            h()
            b.helper()
    """)
    assert calls_from(index_of(two_helpers), c, "run") == [
        ("Function", "a.py", None, "helper"), ("Function", "b.py", None, "helper")]


def test_ambiguous_bare_name_without_import_creates_no_edge(two_helpers):
    c = write(two_helpers, "c.py", "def run():\n    return helper()\n")
    assert calls_from(index_of(two_helpers), c, "run") == []


def test_self_method_links_to_the_method_in_the_same_class(tmp_path):
    m = write(tmp_path, "m.py", """
        class A:
            def save(self):
                pass
            def run(self):
                self.save()
        class B:
            def save(self):
                pass
    """)
    assert calls_from(index_of(tmp_path), m, "run", cls="A") == [("Method", "m.py", "A", "save")]


# ── resolution order and the rest of the rules ───────────────────────────

def test_same_file_definition_wins_over_other_files(two_helpers):
    d = write(two_helpers, "d.py", """
        def helper():
            return 'd'
        def run():
            return helper()
    """)
    assert calls_from(index_of(two_helpers), d, "run") == [("Function", "d.py", None, "helper")]


def test_globally_unique_bare_name_links_without_an_import(tmp_path):
    write(tmp_path, "a.py", "def only_here():\n    pass\n")
    c = write(tmp_path, "c.py", "def run():\n    only_here()\n")
    assert calls_from(index_of(tmp_path), c, "run") == [("Function", "a.py", None, "only_here")]


def test_bare_name_never_resolves_to_a_method(tmp_path):
    write(tmp_path, "a.py", "class A:\n    def unique_method(self):\n        pass\n")
    c = write(tmp_path, "c.py", "def run():\n    unique_method()\n")
    assert calls_from(index_of(tmp_path), c, "run") == []


def test_external_import_shadows_a_repo_function_of_the_same_name(tmp_path):
    write(tmp_path, "a.py", "def dumps():\n    pass\n")
    c = write(tmp_path, "c.py", """
        from json import dumps
        def run():
            dumps()
    """)
    assert calls_from(index_of(tmp_path), c, "run") == []


def test_calling_a_class_creates_no_edge(tmp_path):
    write(tmp_path, "a.py", "class Thing:\n    def __init__(self):\n        pass\n")
    c = write(tmp_path, "c.py", "from a import Thing\ndef run():\n    Thing()\n")
    assert calls_from(index_of(tmp_path), c, "run") == []


def test_package_reexport_is_followed_to_the_defining_file(tmp_path):
    write(tmp_path, "pkg/__init__.py", "from .core import helper\n")
    write(tmp_path, "pkg/core.py", "def helper():\n    pass\n")
    write(tmp_path, "other.py", "def helper():\n    pass\n")
    c = write(tmp_path, "c.py", "from pkg import helper\ndef run():\n    helper()\n")
    assert calls_from(index_of(tmp_path), c, "run") == [
        ("Function", os.path.join("pkg", "core.py"), None, "helper")]


def test_relative_import_inside_a_package(tmp_path):
    write(tmp_path, "pkg/__init__.py", "")
    write(tmp_path, "pkg/core.py", "def helper():\n    pass\n")
    write(tmp_path, "other.py", "def helper():\n    pass\n")
    user = write(tmp_path, "pkg/user.py", "from .core import helper\ndef run():\n    helper()\n")
    assert calls_from(index_of(tmp_path), user, "run") == [("Function", "core.py", None, "helper")]


def test_submodule_imported_from_a_package(tmp_path):
    write(tmp_path, "pkg/__init__.py", "")
    write(tmp_path, "pkg/core.py", "def helper():\n    pass\n")
    write(tmp_path, "other.py", "def helper():\n    pass\n")
    c = write(tmp_path, "c.py", """
        import pkg.core
        from pkg import core
        def run():
            core.helper()
            pkg.core.helper()
    """)
    target = ("Function", os.path.join("pkg", "core.py"), None, "helper")
    assert calls_from(index_of(tmp_path), c, "run") == [target, target]


def test_star_import(two_helpers):
    c = write(two_helpers, "c.py", "from b import *\ndef run():\n    helper()\n")
    assert calls_from(index_of(two_helpers), c, "run") == [("Function", "b.py", None, "helper")]


def test_method_inherited_through_self_and_super(tmp_path):
    write(tmp_path, "base.py", """
        class Base:
            def __init__(self):
                pass
            def save(self):
                pass
    """)
    m = write(tmp_path, "m.py", """
        from base import Base
        class Child(Base):
            def __init__(self):
                super().__init__()
                self.save()
        class Other:
            def __init__(self):
                pass
    """)
    assert calls_from(index_of(tmp_path), m, "__init__", cls="Child") == [
        ("Method", "base.py", "Base", "__init__"), ("Method", "base.py", "Base", "save")]


def test_self_method_missing_from_the_class_chain_creates_no_edge(tmp_path):
    m = write(tmp_path, "m.py", """
        class A(SomeExternalBase):
            def run(self):
                self.unique_elsewhere()
        class B:
            def unique_elsewhere(self):
                pass
    """)
    assert calls_from(index_of(tmp_path), m, "run", cls="A") == []


def test_class_attribute_call(tmp_path):
    # undecorated on purpose: decorated definitions are not graph nodes yet
    write(tmp_path, "a.py", "class Thing:\n    def build():\n        pass\n")
    c = write(tmp_path, "c.py", "from a import Thing\ndef run():\n    Thing.build()\n")
    assert calls_from(index_of(tmp_path), c, "run") == [("Method", "a.py", "Thing", "build")]


def test_unknown_receiver_falls_back_to_a_unique_name(tmp_path):
    write(tmp_path, "a.py", "class Store:\n    def persist(self):\n        pass\n")
    write(tmp_path, "b.py", "class X:\n    def get(self):\n        pass\nclass Y:\n"
                            "    def get(self):\n        pass\n")
    c = write(tmp_path, "c.py", "def run(obj):\n    obj.persist()\n    obj.get()\n")
    assert calls_from(index_of(tmp_path), c, "run") == [("Method", "a.py", "Store", "persist")]


def test_unknown_receiver_does_not_bind_to_a_same_file_method(tmp_path):
    write(tmp_path, "other.py", "class Cache:\n    def get(self):\n        pass\n")
    m = write(tmp_path, "router.py", """
        class Router:
            def get(self):
                pass
        def handle(scope):
            return scope.get("type")
    """)
    assert calls_from(index_of(tmp_path), m, "handle") == []


def test_import_cycles_terminate(tmp_path):
    write(tmp_path, "a.py", "from b import thing\n")
    write(tmp_path, "b.py", "from a import thing\n")
    c = write(tmp_path, "c.py", "from a import thing\ndef run():\n    thing()\n")
    assert calls_from(index_of(tmp_path), c, "run") == []


def test_closest_module_wins_for_ambiguous_absolute_imports(tmp_path):
    write(tmp_path, "one/utils.py", "def helper():\n    pass\n")
    write(tmp_path, "two/utils.py", "def helper():\n    pass\n")
    c = write(tmp_path, "two/main.py", "from utils import helper\ndef run():\n    helper()\n")
    assert calls_from(index_of(tmp_path), c, "run") == [("Function", "utils.py", None, "helper")]


# ── IMPORTS edges ────────────────────────────────────────────────────────

def test_import_targets_are_repo_internal_files(tmp_path):
    a = write(tmp_path, "a.py", "def helper():\n    pass\n")
    init = write(tmp_path, "pkg/__init__.py", "")
    core = write(tmp_path, "pkg/core.py", "")
    c = write(tmp_path, "c.py", """
        import os
        import a
        from pkg import core
        from pkg import nothing_here
        import requests
    """)
    assert index_of(tmp_path).import_targets(c) == {a, core, init}


def test_importers_closure_follows_reexports(tmp_path):
    core = write(tmp_path, "pkg/core.py", "def helper():\n    pass\n")
    init = write(tmp_path, "pkg/__init__.py", "from .core import helper\n")
    c = write(tmp_path, "c.py", "from pkg import helper\n")
    write(tmp_path, "d.py", "import os\n")
    assert index_of(tmp_path).importers_of({core}) == {init, c}


# ── zombie check input ───────────────────────────────────────────────────

class _FakeSession:
    def __init__(self, rows):
        self.rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def run(self, *a, **k):
        return iter(self.rows)


def _fake_driver(rows):
    return type("D", (), {"session": lambda self: _FakeSession(rows)})()


def test_imported_modules_come_from_the_graph(tmp_path, monkeypatch):
    import api
    import db
    write(tmp_path, "m.py", "import on_disk_only\n")
    monkeypatch.setattr(db, "get_driver", lambda: _fake_driver(
        [{"modules": ["requests", "Some-Pkg"]}, {"modules": ["os"]}]))
    assert api._imported_modules(str(tmp_path)) == {"requests", "some_pkg", "os"}


def test_imported_modules_fall_back_to_the_source_when_not_scanned(tmp_path, monkeypatch):
    import api
    import db
    write(tmp_path, "m.py", "import yaml.loader\nfrom requests import get\nfrom . import sib\n")
    monkeypatch.setattr(db, "get_driver", lambda: _fake_driver([]))
    assert api._imported_modules(str(tmp_path)) == {"yaml", "requests"}
