"""Compare generated APIs and the first route selected at example URLs."""

import json
import re
import sys
from pathlib import Path

from fastapi import __version__
from starlette.routing import Match

from qwenpaw.app._app import app


def selected(path, method):
    scope = dict(
        type="http",
        method=method,
        path=path,
        root_path="",
        scheme="http",
        headers=[],
        query_string=b"",
        app=app,
    )
    for route in app.router.routes:
        match, child = route.matches(scope)
        if match == Match.FULL:
            endpoint = child.get("endpoint")
            if not endpoint:
                return str(sorted(child))
            return getattr(endpoint, "__module__", "") + "." + getattr(
                endpoint, "__qualname__", type(endpoint).__name__
            )
    return "missing"


def main():
    api = app.openapi()
    paths = api["paths"]
    matches = {}
    for template, methods in sorted(paths.items()):
        path = re.sub(r"\{[^}]+\}", "1", template)
        for method in sorted(methods):
            if method.upper() in ("POST", "HEAD", "PUT", "PATCH", "GET", "DELETE", "OPTIONS", "TRACE"):
                matches[method + " " + template] = selected(path, method.upper())
    print("ROUTES", __version__, len(paths), len(matches),
          "distinct matched handlers", len(set(matches.values())),
          "unmatched URLs", list(k for k,v in matches.items() if v=="missing")[:5])
    data = {"api": api, "matches": matches}
    target = Path(sys.argv[1])
    if target.exists():
        old = json.loads(target.read_text())
        changed = [k for k in set(matches) | set(old["matches"]) if matches.get(k) != old["matches"].get(k)]
        print("CHANGED_HANDLERS", len(changed), sorted(changed)[:10])
        print("CHANGED_API_SECTIONS", [k for k in api if api[k] != old["api"].get(k)])
        assert old == json.loads(json.dumps(data))
        print("IDENTICAL_API_AND_MATCHES")
    else:
        target.write_text(json.dumps(data, sort_keys=True))


if __name__ == "__main__":
    main()
