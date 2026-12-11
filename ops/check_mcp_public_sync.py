"""Compare the public MCP tool set in mcp/mcp_skv.py with src/app/mcp_public_tools.py.

Parses the mcp_skv.py literal. Does not import the server and does not read secrets.
"""
import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _literal_set(node):
    if not isinstance(node, ast.Set):
        raise ValueError("VISIBLE is not a set literal")
    out = set()
    for elt in node.elts:
        if not isinstance(elt, ast.Constant) or not isinstance(elt.value, str):
            raise ValueError("VISIBLE has a non-string element")
        out.add(elt.value)
    return out


def mcp_visible(path):
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    found = None
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == "VISIBLE":
                found = _literal_set(node.value)
    if found is None:
        raise ValueError("VISIBLE assignment missing in %s" % path)
    return found


def check(root=None):
    root = Path(root or ROOT)
    src = str(root / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from app.mcp_public_tools import SHORT, VISIBLE

    server = mcp_visible(root / "mcp" / "mcp_skv.py")
    shared = set(VISIBLE)
    errors = []
    if server != shared:
        errors.append("VISIBLE drift: %s" % sorted(server ^ shared))
    missing = sorted(shared - set(SHORT))
    if missing:
        errors.append("SHORT missing %s" % missing)
    return errors


def main():
    errors = check()
    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        return 1
    print("mcp_public_tools sync ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
