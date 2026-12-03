import tree_sitter_python as tspython
from tree_sitter import Language, Parser
from hashing import body_hash, content_hash

PY_LANGUAGE = Language(tspython.language())
parser = Parser(PY_LANGUAGE)

def get_text(source, node):
    return source[node.start_byte:node.end_byte].decode("utf-8")

def _receiver(source, obj):
    """Text of a call's receiver: "", "self", "mod", "pkg.sub", "super()" or "?"."""
    if obj.type == "identifier":
        return get_text(source, obj)
    if obj.type == "attribute":
        inner = obj.child_by_field_name("object")
        attr = obj.child_by_field_name("attribute")
        head = _receiver(source, inner) if inner else "?"
        return "?" if head in ("?", "super()") or not attr else f"{head}.{get_text(source, attr)}"
    if obj.type == "call":
        fn = obj.child_by_field_name("function")
        if fn is not None and fn.type == "identifier" and get_text(source, fn) == "super":
            return "super()"
    return "?"


def find_call_refs(source, node, refs=None, with_lines=False):
    """
    Every call in a function as {"name", "receiver"} (plus "start"/"end"
    lines with with_lines). Like the original extractor it does not descend
    into a call's arguments or receiver.
    """
    if refs is None:
        refs = []
    if node.type == "call":
        func_node = node.child_by_field_name("function")
        ref = None
        if func_node:
            if func_node.type == "attribute":
                attr = func_node.child_by_field_name("attribute")
                obj = func_node.child_by_field_name("object")
                if attr:
                    ref = {"name": get_text(source, attr),
                           "receiver": _receiver(source, obj) if obj else "?"}
            elif func_node.type == "identifier":
                ref = {"name": get_text(source, func_node), "receiver": ""}
        if ref is not None:
            if with_lines:
                ref["start"], ref["end"] = node.start_point[0] + 1, node.end_point[0] + 1
            refs.append(ref)
        return refs
    for child in node.children:
        find_call_refs(source, child, refs, with_lines)
    return refs


def find_calls(source, node):
    """Bare names of the calls in a function (stored on graph nodes as `calls`)."""
    return [r["name"] for r in find_call_refs(source, node)]


def _walk(node):
    yield node
    for child in node.children:
        yield from _walk(child)


def extract_imports(source, root):
    """
    Every import statement in the file, including ones inside functions or
    try blocks, as dicts:
      {"kind": "import", "module": "a.b", "alias": "c"|None, "level": 0}
      {"kind": "from", "module": "sib", "level": 1,
       "names": [{"name": "f", "alias": "g"|None}, ...]}   ("*" for star imports)
    """
    imports = []
    for node in _walk(root):
        if node.type == "import_statement":
            for child in node.children_by_field_name("name"):
                if child.type == "aliased_import":
                    imports.append({"kind": "import", "level": 0,
                                    "module": get_text(source, child.child_by_field_name("name")),
                                    "alias": get_text(source, child.child_by_field_name("alias"))})
                else:
                    imports.append({"kind": "import", "level": 0,
                                    "module": get_text(source, child), "alias": None})
        elif node.type == "import_from_statement":
            module_node = node.child_by_field_name("module_name")
            module, level = "", 0
            if module_node is not None and module_node.type == "relative_import":
                for part in module_node.children:
                    if part.type == "import_prefix":
                        level = get_text(source, part).count(".")
                    elif part.type == "dotted_name":
                        module = get_text(source, part)
            elif module_node is not None:
                module = get_text(source, module_node)
            names = []
            for child in node.children_by_field_name("name"):
                if child.type == "aliased_import":
                    names.append({"name": get_text(source, child.child_by_field_name("name")),
                                  "alias": get_text(source, child.child_by_field_name("alias"))})
                else:
                    names.append({"name": get_text(source, child), "alias": None})
            if any(c.type == "wildcard_import" for c in node.children):
                names.append({"name": "*", "alias": None})
            imports.append({"kind": "from", "module": module, "level": level, "names": names})
    return imports


def imported_modules(imports):
    """Top-level names of absolute imports (os, requests, ...), for the zombie check."""
    return sorted({i["module"].split(".")[0] for i in imports
                   if i["level"] == 0 and i["module"]})


def _unwrap(node):
    """(definition, outer) for a node, unwrapping a decorated_definition;
    `outer` also spans the decorators."""
    if node.type != "decorated_definition":
        return node, node
    return node.child_by_field_name("definition"), node


def _decorator_names(source, node):
    """Decorators outermost first, without call arguments ("app.get", "property")."""
    names = []
    if node.type != "decorated_definition":
        return names
    for child in node.children:
        if child.type != "decorator":
            continue
        expr = next((c for c in child.children if c.is_named), None)
        if expr is None:
            continue
        if expr.type == "call":
            expr = expr.child_by_field_name("function") or expr
        names.append(get_text(source, expr))
    return names


def _definitions(source, parent, kind):
    """(definition, outer, decorators) for each `kind` definition directly in parent."""
    for child in parent.children:
        definition, outer = _unwrap(child)
        if definition is not None and definition.type == kind:
            yield definition, outer, _decorator_names(source, outer)


def _function_entry(source, definition, outer, decorators):
    name_node = definition.child_by_field_name("name")
    params_node = definition.child_by_field_name("parameters")
    return {
        "name": get_text(source, name_node),
        "params": [
            get_text(source, p) for p in params_node.children
            if p.is_named and p.type == "identifier"
        ],
        # calls in the body only: a decorator's call runs at definition time
        "calls": find_calls(source, definition),
        "call_refs": find_call_refs(source, definition),
        "decorators": decorators,
        # the range and hash cover the decorators, so a fix replaces the
        # whole unit and changing a decorator counts as a change
        "start_line": outer.start_point[0] + 1,
        "end_line": outer.end_point[0] + 1,
        "body_hash": body_hash(get_text(source, outer)),
    }


def extract_functions(source, root):
    return [_function_entry(source, d, o, decs)
            for d, o, decs in _definitions(source, root, "function_definition")]


def extract_classes(source, root):
    classes = []
    for child, outer, decorators in _definitions(source, root, "class_definition"):
        class_name = get_text(source, child.child_by_field_name("name"))

        superclasses = []
        args_node = child.child_by_field_name("superclasses")
        if args_node:
            for arg in args_node.children:
                if arg.is_named and arg.type == "identifier":
                    superclasses.append(get_text(source, arg))

        body = child.child_by_field_name("body")
        methods = [_function_entry(source, d, o, decs)
                   for d, o, decs in _definitions(source, body, "function_definition")]

        classes.append({
            "name": class_name,
            "superclasses": superclasses,
            "methods": methods,
            "decorators": decorators,
            "start_line": outer.start_point[0] + 1,
            "end_line": outer.end_point[0] + 1,
        })
    return classes

def call_sites(source: bytes) -> dict:
    """{(class or None, name): [{"name", "receiver", "start", "end"}]} for one file."""
    root = parser.parse(source).root_node
    sites = {}
    for d, _, _ in _definitions(source, root, "function_definition"):
        sites[(None, get_text(source, d.child_by_field_name("name")))] = \
            find_call_refs(source, d, with_lines=True)
    for c, _, _ in _definitions(source, root, "class_definition"):
        class_name = get_text(source, c.child_by_field_name("name"))
        for d, _, _ in _definitions(source, c.child_by_field_name("body"), "function_definition"):
            sites[(class_name, get_text(source, d.child_by_field_name("name")))] = \
                find_call_refs(source, d, with_lines=True)
    return sites


def parse_file(filepath):
    try:
        with open(filepath, "rb") as f:
            source = f.read()
    except Exception as e:
        return _failed(filepath, e)
    return parse_source(source, filepath)


def _failed(filepath, error):
    return {"filepath": filepath, "hash": None, "imports": [], "imported_modules": [],
            "functions": [], "classes": [], "error": str(error)}


def parse_source(source: bytes, filepath: str):
    """parse_file for content that isn't on disk (e.g. a file at a git revision)."""
    try:
        tree = parser.parse(source)
        root = tree.root_node

        imports = extract_imports(source, root)
        return {
            "filepath": filepath,
            "hash": content_hash(source),
            "imports": imports,
            "imported_modules": imported_modules(imports),
            "functions": extract_functions(source, root),
            "classes": extract_classes(source, root),
            "error": None
        }

    except Exception as e:
        return _failed(filepath, e)
