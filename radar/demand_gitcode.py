"""Read-only MindIE GitCode SSR parser. No network calls or project imports."""
import json
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup


def parse_mindie(html):
    """Return {kind, page, issues, counts, filter_state} from a list/detail HTML."""
    script = BeautifulSoup(html, "html.parser").select_one('script#__NUXT_DATA__[type="application/json"]')
    if script is None:
        raise ValueError("Missing SSR Nuxt data; not a successfully read issue page")
    pool = json.loads(script.string or script.get_text())
    if not isinstance(pool, list):
        raise ValueError("Unexpected Nuxt data format")

    # shortcut: project only flat issue fields; revisit if Nuxt adds other wrappers.
    def deref(ref):
        for _ in range(4):
            if type(ref) is not int or not 0 <= ref < len(pool):
                raise ValueError("Invalid Nuxt reference")
            value = pool[ref]
            if isinstance(value, list) and len(value) == 2 and value[0] in ("ShallowReactive", "Reactive"):
                ref = value[1]
            else:
                return value
        raise ValueError("Unexpected Nuxt wrapper depth")

    root = deref(0)
    data = deref(root["data"])
    keys = [key for key in data if key.startswith((
        "issue-list:project:Ascend%2FMindIE-LLM:",
        "issue-detail:Ascend%2FMindIE-LLM:",
    ))]
    if len(keys) != 1:
        raise ValueError("Missing or ambiguous MindIE issue payload")
    kind = "list" if keys[0].startswith("issue-list:") else "detail"
    payload = deref(data[keys[0]])
    records = [deref(ref) for ref in deref(payload["list"])] if kind == "list" else [payload]
    issues = []
    for raw in records:
        issue = {key: deref(raw[key]) for key in (
            "iid", "title", "description", "created_at", "updated_at", "state", "web_url"
        )}
        issue["body"] = issue.pop("description")
        issue["url"] = issue.pop("web_url")
        if type(issue["iid"]) is not int or not isinstance(issue["title"], str) or not issue["title"]:
            raise ValueError("Invalid issue identity/title")
        expected = "https://gitcode.com/Ascend/MindIE-LLM/issues/" + str(issue["iid"])
        if issue["url"] != expected or issue["state"] not in ("opened", "closed"):
            raise ValueError("Unexpected issue URL/state")
        for key in ("created_at", "updated_at"):
            if not isinstance(issue[key], str) or datetime.fromisoformat(issue[key].replace("Z", "+00:00")).tzinfo is None:
                raise ValueError("Missing absolute issue date")
        if kind == "detail" and not isinstance(issue["body"], str):
            raise ValueError("Detail page did not supply the issue body")
        issues.append(issue)
    path = deref(root["path"])
    page = int(parse_qs(urlsplit(path).query).get("page", ["1"])[0])
    counts = {key: deref(ref) for key, ref in deref(payload["counts"]).items()} if kind == "list" else None
    params = deref(payload["params"]) if kind == "list" else None
    return {"kind": kind, "page": page, "issues": issues, "counts": counts,
            "filter_state": deref(params["state"]) if params else None}

