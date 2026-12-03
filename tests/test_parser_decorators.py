"""Decorated functions, methods and classes are graph entities, with their decorators."""
import textwrap

from parser import parse_file
from resolver import Index

SOURCE = textwrap.dedent('''
    import functools
    from fastapi import FastAPI

    app = FastAPI()


    @app.get("/items/{item_id}")
    def read_item(item_id: int):
        return load(item_id)


    def plain():
        pass


    class Repo:
        @property
        def size(self):
            return len(self.items)

        @staticmethod
        def build():
            return Repo()

        @functools.lru_cache(maxsize=None)
        @classmethod
        def cached(cls, key):
            return cls.lookup(key)

        def lookup(self, key):
            return key


    @functools.total_ordering
    class Version:
        def __lt__(self, other):
            return True
''')


def parsed(tmp_path, source=SOURCE):
    path = tmp_path / "m.py"
    path.write_text(source)
    return parse_file(str(path))


def by_name(items):
    return {i["name"]: i for i in items}


def test_decorated_function_is_extracted_with_its_decorator(tmp_path):
    functions = by_name(parsed(tmp_path)["functions"])
    assert set(functions) == {"read_item", "plain"}
    assert functions["read_item"]["decorators"] == ["app.get"]
    assert functions["plain"]["decorators"] == []


def test_decorated_methods_are_extracted(tmp_path):
    repo = by_name(parsed(tmp_path)["classes"])["Repo"]
    methods = by_name(repo["methods"])
    assert set(methods) == {"size", "build", "cached", "lookup"}
    assert methods["size"]["decorators"] == ["property"]
    assert methods["build"]["decorators"] == ["staticmethod"]
    # two decorators, outermost first, call arguments dropped
    assert methods["cached"]["decorators"] == ["functools.lru_cache", "classmethod"]
    assert methods["lookup"]["decorators"] == []


def test_decorated_class_is_extracted(tmp_path):
    classes = by_name(parsed(tmp_path)["classes"])
    assert classes["Version"]["decorators"] == ["functools.total_ordering"]
    assert [m["name"] for m in classes["Version"]["methods"]] == ["__lt__"]
    assert classes["Repo"]["decorators"] == []


def test_line_range_starts_at_the_first_decorator(tmp_path):
    lines = SOURCE.splitlines()
    functions = by_name(parsed(tmp_path)["functions"])
    start = functions["read_item"]["start_line"]
    assert lines[start - 1].startswith('@app.get("/items/{item_id}")')
    assert lines[functions["read_item"]["end_line"] - 1].strip() == "return load(item_id)"
    cached = by_name(by_name(parsed(tmp_path)["classes"])["Repo"]["methods"])["cached"]
    assert lines[cached["start_line"] - 1].strip() == "@functools.lru_cache(maxsize=None)"


def test_decorator_calls_are_not_calls_made_by_the_function(tmp_path):
    functions = by_name(parsed(tmp_path)["functions"])
    assert functions["read_item"]["calls"] == ["load"]
    cached = by_name(by_name(parsed(tmp_path)["classes"])["Repo"]["methods"])["cached"]
    assert cached["call_refs"] == [{"name": "lookup", "receiver": "cls"}]


def test_changing_a_decorator_changes_the_body_hash(tmp_path):
    before = by_name(parsed(tmp_path)["functions"])["read_item"]["body_hash"]
    after = by_name(parsed(tmp_path, SOURCE.replace('@app.get("/items', '@app.post("/items'))
                    ["functions"])["read_item"]["body_hash"]
    assert before != after


def test_decorated_methods_take_part_in_call_resolution(tmp_path):
    p = parsed(tmp_path)
    index = Index.from_parsed([p])
    ref = {"name": "lookup", "receiver": "cls"}
    assert index.resolve_call(p["filepath"], "Repo", ref) == [
        ("Method", p["filepath"], "Repo", "lookup")]
    ref = {"name": "build", "receiver": "Repo"}
    assert index.resolve_call(p["filepath"], None, ref) == [
        ("Method", p["filepath"], "Repo", "build")]
