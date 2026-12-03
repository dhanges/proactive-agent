"""
Import-aware call resolution. Pure Python over an in-memory index of one
repository's definitions and imports; graph_writer builds the index from the
graph and writes the edges.

A call is resolved, in order:
  1. a name imported into the file: the import is followed (through package
     re-exports and star imports) to the file that defines it. An import that
     leads outside the repository (os, requests, ...) resolves to nothing.
  2. a function defined in the same file.
  3. a name defined exactly once in the repository.
Otherwise the call is left unresolved and gets no edge.

Calls on `self` / `cls` resolve to the method in the enclosing class or the
nearest base class that can be resolved; `super().m()` starts at the bases.
`mod.f()` and `Klass.m()` resolve through the module or class named by the
receiver. A bare call never resolves to a method, and calling a class (a
constructor) creates no edge. For other receivers (`obj.m()`, whose type is
unknown) only step 3 applies: a function or method named `m` defined once
in the repository. (A same-file step for these linked most dict calls such
as `scope.get()` to an unrelated method named `get`.)
"""
import os
from dataclasses import dataclass, field

MAX_DEPTH = 12          # import chains longer than this are treated as unresolved
EXTERNAL = ("external",)  # bound by an import, but not to anything in this repo


@dataclass
class FileInfo:
    path: str
    functions: set
    classes: dict                  # name -> {"methods": set, "superclasses": list}
    imports: list
    call_refs: dict = field(default_factory=dict)   # (class or None, name) -> [ref]
    bindings: dict = field(default_factory=dict)    # local name -> import binding
    stars: list = field(default_factory=list)       # [(module, level)]


def repo_root(path: str) -> str:
    """The nearest ancestor with a .git folder, else the directory itself."""
    start = os.path.abspath(path if os.path.isdir(path) else os.path.dirname(path))
    current = start
    while True:
        if os.path.isdir(os.path.join(current, ".git")):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return start
        current = parent


def encode_ref(ref: dict) -> str:
    return f"{ref['receiver']}|{ref['name']}"


def decode_ref(text: str) -> dict:
    receiver, _, name = text.rpartition("|")
    return {"name": name, "receiver": receiver}


class Index:
    def __init__(self):
        self.files = {}
        self._suffix = None
        self._by_name = None

    # ── building ─────────────────────────────────────────────────────────

    @classmethod
    def from_parsed(cls, parsed_files) -> "Index":
        index = cls()
        for p in parsed_files:
            if p.get("error"):
                continue
            refs = {(None, f["name"]): f.get("call_refs", []) for f in p["functions"]}
            for c in p["classes"]:
                for m in c["methods"]:
                    refs[(c["name"], m["name"])] = m.get("call_refs", [])
            index.add_file(
                p["filepath"],
                functions=[f["name"] for f in p["functions"]],
                classes={c["name"]: {"methods": [m["name"] for m in c["methods"]],
                                     "superclasses": c["superclasses"]}
                         for c in p["classes"]},
                imports=p["imports"], call_refs=refs)
        return index

    def add_file(self, path, functions, classes, imports, call_refs=None):
        info = FileInfo(path=path, functions=set(functions),
                        classes={name: {"methods": set(c["methods"]),
                                        "superclasses": list(c["superclasses"] or [])}
                                 for name, c in classes.items()},
                        imports=list(imports or []), call_refs=dict(call_refs or {}))
        for imp in info.imports:
            if imp["kind"] == "import":
                if imp.get("alias"):
                    info.bindings[imp["alias"]] = ("module", imp["module"], True)
                else:  # `import a.b` binds `a`
                    head = imp["module"].split(".")[0]
                    info.bindings[head] = ("module", head, False)
            else:
                for n in imp["names"]:
                    if n["name"] == "*":
                        info.stars.append((imp["module"], imp["level"]))
                    else:
                        info.bindings[n["alias"] or n["name"]] = (
                            "from", imp["module"], imp["level"], n["name"])
        self.files[path] = info
        self._suffix = self._by_name = None

    # ── modules ──────────────────────────────────────────────────────────

    def _suffix_map(self):
        if self._suffix is None:
            self._suffix = {}
            for path in self.files:
                comps = [c for c in path.split(os.sep) if c]
                if not comps[-1].endswith(".py"):
                    continue
                mod = comps[:-1] if comps[-1] == "__init__.py" else comps[:-1] + [comps[-1][:-3]]
                for k in range(1, len(mod) + 1):
                    self._suffix.setdefault(tuple(mod[-k:]), []).append(path)
        return self._suffix

    @staticmethod
    def _shared_depth(a, b):
        n = 0
        for x, y in zip(os.path.dirname(a).split(os.sep), os.path.dirname(b).split(os.sep)):
            if x != y:
                break
            n += 1
        return n

    def resolve_module(self, importer, module, level=0):
        """The repo file for a module name as imported from `importer`, or None."""
        if level:
            base = os.path.dirname(importer)
            for _ in range(level - 1):
                base = os.path.dirname(base)
            parts = module.split(".") if module else []
            candidate = os.path.join(base, *parts)
            if parts and candidate + ".py" in self.files:
                return candidate + ".py"
            init = os.path.join(candidate, "__init__.py")
            return init if init in self.files else None
        if not module:
            return None
        found = self._suffix_map().get(tuple(module.split(".")))
        if not found:
            return None
        # several files fit (utils.py in two folders): the closest one wins
        return min(found, key=lambda p: (-self._shared_depth(importer, p), len(p), p))

    def _submodule(self, init_file, name):
        folder = os.path.dirname(init_file)
        for candidate in (os.path.join(folder, name + ".py"),
                          os.path.join(folder, name, "__init__.py")):
            if candidate in self.files:
                return candidate
        return None

    # ── names ────────────────────────────────────────────────────────────

    def _follow(self, file, binding, seen):
        if binding[0] == "module":
            found = self.resolve_module(file, binding[1], 0)
            return ("module", found) if found else EXTERNAL
        _, module, level, original = binding
        base = self.resolve_module(file, module, level)
        if base:
            symbol = self.lookup_symbol(base, original, seen)
            if symbol:
                return symbol
        sub = self.resolve_module(file, f"{module}.{original}" if module else original, level)
        return ("module", sub) if sub else EXTERNAL

    def lookup_symbol(self, file, name, seen=None):
        """What `name` means as an attribute of module `file` (definitions first)."""
        seen = set() if seen is None else seen
        if (file, name) in seen or len(seen) > MAX_DEPTH:
            return None
        seen.add((file, name))
        info = self.files.get(file)
        if info is None:
            return None
        if name in info.functions:
            return ("function", file, name)
        if name in info.classes:
            return ("class", file, name)
        if name in info.bindings:
            return self._follow(file, info.bindings[name], seen)
        symbol = self._from_stars(info, name, seen)
        if symbol:
            return symbol
        if os.path.basename(file) == "__init__.py":
            sub = self._submodule(file, name)
            if sub:
                return ("module", sub)
        return None

    def _from_stars(self, info, name, seen):
        for module, level in info.stars:
            target = self.resolve_module(info.path, module, level)
            if target:
                symbol = self.lookup_symbol(target, name, seen)
                if symbol and symbol is not EXTERNAL:
                    return symbol
        return None

    def resolve_name(self, file, name):
        """What a bare `name` means inside `file`: imports first, then definitions."""
        info = self.files.get(file)
        if info is None:
            return None
        seen = {(file, name)}
        if name in info.bindings:
            return self._follow(file, info.bindings[name], seen)
        if name in info.functions:
            return ("function", file, name)
        if name in info.classes:
            return ("class", file, name)
        return self._from_stars(info, name, seen)

    def resolve_expr(self, file, dotted):
        """A dotted receiver like `mod`, `pkg.sub` or `Klass`; None if unknown."""
        parts = dotted.split(".")
        info = self.files.get(file)
        binding = info.bindings.get(parts[0]) if info else None
        symbol, rest = None, parts[1:]
        if binding and binding[0] == "module" and not binding[2]:
            # `import a.b.c` then `a.b.c.f()`: try the longest module prefix
            for k in range(len(parts), 0, -1):
                found = self.resolve_module(file, ".".join(parts[:k]), 0)
                if found:
                    symbol, rest = ("module", found), parts[k:]
                    break
        if symbol is None:
            symbol = self.resolve_name(file, parts[0])
        for part in rest:
            if symbol is None or symbol is EXTERNAL:
                break
            if symbol[0] != "module":
                return None
            symbol = self.lookup_symbol(symbol[1], part)
        return symbol

    # ── classes ──────────────────────────────────────────────────────────

    def method_in_chain(self, file, cls, name, seen=None):
        """("Method", file, class, name) from `cls` or its nearest resolvable base."""
        seen = set() if seen is None else seen
        if (file, cls) in seen or len(seen) > MAX_DEPTH:
            return None
        seen.add((file, cls))
        klass = self.files[file].classes.get(cls) if file in self.files else None
        if klass is None:
            return None
        if name in klass["methods"]:
            return ("Method", file, cls, name)
        return self._in_bases(file, cls, name, seen)

    def _in_bases(self, file, cls, name, seen):
        for base in self.files[file].classes[cls]["superclasses"]:
            symbol = self.resolve_name(file, base)
            if symbol and symbol is not EXTERNAL and symbol[0] == "class":
                found = self.method_in_chain(symbol[1], symbol[2], name, seen)
                if found:
                    return found
        return None

    # ── calls ────────────────────────────────────────────────────────────

    def _names(self):
        if self._by_name is None:
            self._by_name = {}
            for path, info in self.files.items():
                for fn in info.functions:
                    self._by_name.setdefault(fn, []).append(("Function", path, None, fn))
                for cname, c in info.classes.items():
                    for m in c["methods"]:
                        self._by_name.setdefault(m, []).append(("Method", path, cname, m))
        return self._by_name

    def _unique(self, name, functions_only):
        found = [t for t in self._names().get(name, [])
                 if not functions_only or t[0] == "Function"]
        return found if len(found) == 1 else []

    def resolve_call(self, file, cls, ref) -> list:
        """Targets of one call as [(label, file, class, name)]: zero or one."""
        name, receiver = ref["name"], ref["receiver"]
        if file not in self.files:
            return []

        if receiver == "":
            symbol = self.resolve_name(file, name)
            if symbol is EXTERNAL:
                return []
            if symbol:
                return [("Function", symbol[1], None, symbol[2])] if symbol[0] == "function" else []
            return self._unique(name, functions_only=True)

        if receiver in ("self", "cls") and cls:
            found = self.method_in_chain(file, cls, name)
            return [found] if found else []
        if receiver == "super()":
            found = self._in_bases(file, cls, name, {(file, cls)}) if cls else None
            return [found] if found else []

        if receiver != "?":
            symbol = self.resolve_expr(file, receiver)
            if symbol is EXTERNAL:
                return []
            if symbol and symbol[0] == "module":
                target = self.lookup_symbol(symbol[1], name)
                if target and target is not EXTERNAL and target[0] == "function":
                    return [("Function", target[1], None, target[2])]
                return []
            if symbol and symbol[0] == "class":
                found = self.method_in_chain(symbol[1], symbol[2], name)
                return [found] if found else []
            if symbol:
                return []

        # receiver of unknown type (obj.m(), self.attr.m()): only a name defined
        # once in the whole repo. No same-file step here: on FastAPI it mostly
        # linked dict calls like scope.get() to an unrelated method named get.
        return self._unique(name, functions_only=False)

    # ── imports ──────────────────────────────────────────────────────────

    def import_targets(self, file) -> set:
        """Repo files that `file` imports (the IMPORTS edges)."""
        targets = set()
        for imp in self.files[file].imports:
            if imp["kind"] == "import":
                found = self.resolve_module(file, imp["module"], 0)
                if found:
                    targets.add(found)
                continue
            base = self.resolve_module(file, imp["module"], imp["level"])
            for n in imp["names"]:
                sub = None
                if n["name"] != "*":
                    sub = self.resolve_module(
                        file, f"{imp['module']}.{n['name']}" if imp["module"] else n["name"],
                        imp["level"])
                if sub:
                    targets.add(sub)
                elif base:
                    targets.add(base)
        targets.discard(file)
        return targets

    def importers_of(self, files) -> set:
        """Every file that imports one of `files`, directly or through re-exports."""
        reverse = {}
        for path in self.files:
            for target in self.import_targets(path):
                reverse.setdefault(target, set()).add(path)
        start = set(files)
        found, todo = set(), list(start)
        while todo:
            for importer in reverse.get(todo.pop(), ()):
                if importer not in found and importer not in start:
                    found.add(importer)
                    todo.append(importer)
        return found
