import ast
import hashlib


def content_hash(content) -> str:
    """sha256 of raw bytes — changes on any edit, including comments."""
    if isinstance(content, str):
        content = content.encode("utf-8")
    return hashlib.sha256(content).hexdigest()


def file_hash(filepath: str) -> str:
    try:
        with open(filepath, "rb") as f:
            return content_hash(f.read())
    except OSError:
        return None


def _strip_docstring(node):
    body = getattr(node, "body", None)
    if (body and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)):
        node.body = body[1:] or [ast.Pass()]
    return node


def body_hash(function_source: str) -> str:
    """
    Semantic hash of a single function. Ignores comments, whitespace,
    formatting, redundant parentheses, trailing commas and the docstring,
    so only edits that can change behaviour produce a new hash.
    Falls back to a whitespace-insensitive hash if the source can't parse
    on its own (e.g. an indented method body).
    """
    import textwrap
    try:
        tree = ast.parse(textwrap.dedent(function_source))
        node = tree.body[0] if tree.body else tree
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.walk(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef,
                                      ast.ClassDef)):
                    _strip_docstring(child)
        normalized = ast.dump(node, annotate_fields=False,
                              include_attributes=False)
    except SyntaxError:
        normalized = " ".join(function_source.split())
    return content_hash(normalized)
