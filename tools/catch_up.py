#!/usr/bin/env python3
"""catch_up — collect GitHub issue/PR status and related Claude Code turns.

The ``catch-up`` skill runs this to build an issue-centric overview of recent
work. Only deterministic steps live here; deciding what needs attention is
Claude's job (it fills in ``action`` / ``note`` via ``annotate``).

Stages::

    catch_up.py collect [--days N | --since YYYY-MM-DD [--until YYYY-MM-DD]]
                        [--repo owner/name] [--exclude-session SID] [--out-dir DIR]
        -> DIR/rows.json   one row per issue (plus its PR), state, times, flags
        -> DIR/turns.json  per-row conversation turns
    catch_up.py annotate DIR [--file notes.json]   (default: JSON on stdin)
    catch_up.py render DIR [--no-conversations] [--inline]   -> DIR/index.html
    catch_up.py summary DIR [--url URL]                      -> terminal summary
    catch_up.py artifact-url [--set URL]
"""

from __future__ import annotations

import argparse
import html
import json
import re
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common  # noqa: E402
from daily_report import _iter_jsonl, _parse_ts  # noqa: E402

TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "skills" / "catch-up" / "template.html"
PLACEHOLDER = "/*__CATCHUP_DATA__*/null"
TITLE_PLACEHOLDER = "__CATCHUP_TITLE__"
TEXT_LIMIT = 8000
TRUNK_BRANCHES = {"main", "master", "develop", "HEAD", ""}

ISSUE_FIELDS = "number,title,state,stateReason,createdAt,closedAt,updatedAt,url"
PR_FIELDS = ("number,title,state,headRefName,createdAt,mergedAt,closedAt,updatedAt,"
             "url,isDraft,mergeable,closingIssuesReferences")


# ----------------------------------------------------------------------
# References
# ----------------------------------------------------------------------

_REF_RES = (
    re.compile(r"(?<![\w&#])#(\d+)\b"),
    re.compile(r"\b(?:issues|pull)/(\d+)\b"),
)
_BRANCH_NUM_RE = re.compile(r"(?:^|[/_-])(\d+)(?=[-_/]|$)")


def extract_refs(text: str) -> set[int]:
    """Issue/PR numbers mentioned as ``#N``, ``issues/N`` or ``pull/N``."""
    found: set[int] = set()
    for rx in _REF_RES:
        found.update(int(m) for m in rx.findall(text or ""))
    return found


def branch_number(branch: str | None) -> int | None:
    """Number embedded in a branch name (``feature/338-x``, ``auto/issue-12-y``)."""
    if not branch:
        return None
    m = _BRANCH_NUM_RE.search(branch)
    return int(m.group(1)) if m else None


# ----------------------------------------------------------------------
# Transcript parsing
# ----------------------------------------------------------------------

_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
_CMD_NAME_RE = re.compile(r"<command-name>(.*?)</command-name>", re.S)
_CMD_ARGS_RE = re.compile(r"<command-args>(.*?)</command-args>", re.S)
_NOISE_PREFIXES = ("<local-command", "<task-notification", "[Request interrupted")


def _clip(text: str) -> str:
    return text if len(text) <= TEXT_LIMIT else text[: TEXT_LIMIT - 1] + "…"


def prompt_text(obj: dict, exclude_compact: bool = False) -> str | None:
    """Human prompt text of a transcript record, or ``None`` for noise.

    With ``exclude_compact``, the summary Claude Code writes after a
    ``/compact`` (``isCompactSummary``) is treated as noise too.
    """
    if obj.get("type") != "user" or obj.get("isMeta") or obj.get("isSidechain"):
        return None
    if exclude_compact and obj.get("isCompactSummary"):
        return None
    content = (obj.get("message") or {}).get("content")
    if isinstance(content, str):
        raw = content
    elif isinstance(content, list):
        parts = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_result":
                return None
            if block.get("type") == "text":
                parts.append(block.get("text") or "")
        raw = "\n".join(parts)
    else:
        return None
    text = _REMINDER_RE.sub("", raw).strip()
    name = _CMD_NAME_RE.search(text)
    if name:
        args = _CMD_ARGS_RE.search(text)
        text = " ".join(s for s in (name.group(1).strip(),
                                    args.group(1).strip() if args else "") if s)
    if not text or text.startswith(_NOISE_PREFIXES):
        return None
    return text


_INPUT_KEYS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


def _input_total(usage: dict) -> int:
    return sum(int(usage.get(k) or 0) for k in _INPUT_KEYS)


def _ctx_total(usage: dict) -> int:
    return _input_total(usage) + int(usage.get("output_tokens") or 0)


def parse_session(objs, session_id: str, exclude_compact: bool = False) -> list[dict]:
    """Split a transcript into turns: one human prompt plus the replies after it.

    With ``exclude_compact``, replies after a compact summary stay in the turn
    of the prompt that preceded the compaction.
    """
    turns: list[dict] = []
    cur = None
    seen_ids: set = set()

    def close():
        if cur is None:
            return
        cur["answer"] = _clip("\n\n".join(cur.pop("_answers")))
        cur["refs"] = sorted(extract_refs(cur["prompt"] + "\n" + cur["answer"]))
        turns.append(cur)

    for obj in objs:
        prompt = prompt_text(obj, exclude_compact)
        if prompt is not None:
            close()
            cur = {"session": session_id, "ts": obj.get("timestamp"),
                   "branch": obj.get("gitBranch"), "prompt": _clip(prompt),
                   "_answers": [], "ctx": 0, "input": 0, "output": 0}
            seen_ids = set()
            continue
        if cur is None or obj.get("type") != "assistant" or obj.get("isSidechain"):
            continue
        msg = obj.get("message") or {}
        for block in msg.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                t = (block.get("text") or "").strip()
                if t:
                    cur["_answers"].append(t)
        usage = msg.get("usage")
        if isinstance(usage, dict):
            cur["ctx"] = _ctx_total(usage)
            mid = msg.get("id")
            if mid not in seen_ids:
                if mid:
                    seen_ids.add(mid)
                cur["input"] += _input_total(usage)
                cur["output"] += int(usage.get("output_tokens") or 0)
    close()
    return turns


# ----------------------------------------------------------------------
# Rows
# ----------------------------------------------------------------------

_TITLE_REF_RE = re.compile(r"#(\d+)\b")


def link_prs(issues: list[dict], prs: list[dict]) -> dict[int, int | None]:
    """Map PR number -> linked issue number.

    Priority: closingIssuesReferences, then the branch-name number, then a
    ``#N`` in the PR title. The latter two must name a known issue.
    """
    known = {i["number"] for i in issues}
    out: dict[int, int | None] = {}
    for p in prs:
        linked = None
        closing = [c.get("number") for c in p.get("closingIssuesReferences") or []]
        if closing:
            linked = closing[0]
        else:
            n = branch_number(p.get("headRefName"))
            if n in known:
                linked = n
            else:
                for m in _TITLE_REF_RE.findall(p.get("title") or ""):
                    if int(m) in known:
                        linked = int(m)
                        break
        out[p["number"]] = linked
    return out


def _pr_rank(p: dict):
    state_rank = {"OPEN": 2, "MERGED": 1}.get(p.get("state"), 0)
    return (state_rank, p.get("createdAt") or "")


def _pr_view(p: dict) -> dict:
    return {k: p.get(k) for k in ("number", "title", "url", "state", "createdAt",
                                  "mergedAt", "closedAt", "isDraft", "mergeable")} | {
        "branch": p.get("headRefName")}


def _issue_view(i: dict) -> dict:
    return {k: i.get(k) for k in ("number", "title", "url", "state", "stateReason",
                                  "createdAt", "closedAt")}


def _in_window(ts, start, end) -> bool:
    dt = _parse_ts(ts)
    return dt is not None and start <= dt < end


def build_rows(issues, prs, local_branches, remote_branches, active, start, end,
               now, stale_days) -> list[dict]:
    """One row per issue (with its primary PR) plus one per unlinked PR.

    A row is kept when it is still open, was updated inside the window, or
    one of its numbers appears in ``active`` (mentioned in recent turns).
    """
    links = link_prs(issues, prs)
    by_issue: dict[int, list[dict]] = {}
    unlinked = []
    for p in prs:
        n = links[p["number"]]
        (by_issue.setdefault(n, []) if n is not None else unlinked).append(p)
    issue_numbers = {i["number"] for i in issues}
    for n in [n for n in by_issue if n not in issue_numbers]:
        unlinked.extend(by_issue.pop(n))

    remote_names = {r.split("/", 1)[1] for r in remote_branches if "/" in r}
    pr_heads = {x.get("headRefName") for x in prs}
    groups = [(i, sorted(by_issue.get(i["number"], []), key=_pr_rank, reverse=True))
              for i in issues] + [(None, [p]) for p in unlinked]

    rows = []
    for iss, plist in groups:
        p = plist[0] if plist else None
        others = [x["number"] for x in plist[1:]]
        open_ = (iss is not None and iss["state"] == "OPEN") or (p and p["state"] == "OPEN")
        updated = [x.get("updatedAt") for x in ([iss] if iss else []) + plist]
        numbers = {x["number"] for x in ([iss] if iss else []) + plist}
        if not (open_ or any(_in_window(u, start, end) for u in updated) or numbers & active):
            continue

        flags = []
        branch = p.get("headRefName") if p else None
        if p:
            status = {"MERGED": "merged", "OPEN": "open"}.get(p["state"], "closed")
            if p["state"] == "MERGED" and iss and iss["state"] == "OPEN":
                flags.append("merged-but-issue-open")
            if p["state"] == "OPEN":
                flags.append("pr-open")
                if p.get("mergeable") == "CONFLICTING":
                    flags.append("conflict")
        else:
            status = "no-pr" if iss["state"] == "OPEN" else "closed"
            local = [b for b in local_branches
                     if b not in TRUNK_BRANCHES and branch_number(b) == iss["number"]]
            if local:
                branch = local[0]
            if iss["state"] == "OPEN":
                flags.append("no-pr")

        # Unpushed work: branches of an open issue that are neither a PR head
        # nor on the remote, whether or not the issue already has PRs.
        unpushed = []
        if iss is not None and iss["state"] == "OPEN":
            unpushed = [b for b in local_branches
                        if b not in TRUNK_BRANCHES and branch_number(b) == iss["number"]
                        and b not in pr_heads and b not in remote_names]
            if unpushed:
                flags.append("branch-local-only")

        created = (iss or p).get("createdAt")
        created_dt = _parse_ts(created)
        age = (now - created_dt).days if created_dt else None
        if open_ and age is not None and age >= stale_days:
            flags.append("long-open")

        rows.append({
            "id": f"i{iss['number']}" if iss else f"p{p['number']}",
            "issue": _issue_view(iss) if iss else None,
            "pr": _pr_view(p) if p else None,
            "other_prs": others,
            "branch": branch,
            "local_branches": unpushed,
            "status": status,
            "start": p.get("createdAt") if p else iss.get("createdAt"),
            "end": (p.get("mergedAt") or p.get("closedAt")) if p else None,
            "age_days": age,
            "flags": flags,
            "action": "",
            "note": "",
        })
    rows.sort(key=lambda r: r["start"] or "")
    return rows


def _row_numbers(row: dict) -> set[int]:
    nums = set(row["other_prs"])
    for key in ("issue", "pr"):
        if row[key]:
            nums.add(row[key]["number"])
    return nums


def assign_turns(rows: list[dict], turns: list[dict]) -> dict[str, list[dict]]:
    """Map row id -> turns related by branch match and/or number mention."""
    out: dict[str, list[dict]] = {}
    for row in rows:
        nums = _row_numbers(row)
        branches = {b for b in [row.get("branch"), *row.get("local_branches", [])]
                    if b and b not in TRUNK_BRANCHES}
        picked = []
        for t in turns:
            basis = []
            if t.get("branch") in branches:
                basis.append("branch")
            if nums & set(t.get("refs") or []):
                basis.append("mention")
            if basis:
                item = {k: v for k, v in t.items() if k != "refs"}
                item["basis"] = basis
                picked.append(item)
        if picked:
            out[row["id"]] = sorted(picked, key=lambda x: x.get("ts") or "")
    return out


def attach_stats(rows: list[dict], assigned: dict[str, list[dict]]) -> None:
    for row in rows:
        ts = assigned.get(row["id"], [])
        row["stats"] = {"turns": len(ts),
                        "max_ctx": max((t["ctx"] for t in ts), default=0),
                        "input": sum(t.get("input", 0) for t in ts),
                        "output": sum(t["output"] for t in ts)}


def annotate(rows: list[dict], notes: dict) -> list[str]:
    """Apply ``{row_id: {action, note}}``; return ids that matched no row."""
    index = {r["id"]: r for r in rows}
    unknown = []
    for rid, vals in notes.items():
        row = index.get(rid)
        if row is None:
            unknown.append(rid)
            continue
        for key in ("action", "note"):
            if key in vals:
                row[key] = vals[key] or ""
    return unknown


# ----------------------------------------------------------------------
# Output
# ----------------------------------------------------------------------

def row_label(row: dict) -> str:
    if row["pr"] and row["issue"]:
        return f"#{row['pr']['number']}（#{row['issue']['number']}）"
    return f"#{(row['issue'] or row['pr'])['number']}"


def _window(meta: dict):
    """``(start, end)`` datetimes in the zone the window was recorded in."""
    start = _parse_ts(meta.get("start"))
    if start is None:
        return None, None
    start = _parse_ts(meta["start"], start.tzinfo)
    return start, _parse_ts(meta.get("end"), start.tzinfo)


def period_label(meta: dict) -> str:
    """``M/D–M/D`` for the collected window, or ``""`` when unknown."""
    start, end = _window(meta)
    if start is None or end is None:
        return ""
    return f"{start.month}/{start.day}–{end.month}/{end.day}"


def page_title(meta: dict) -> str:
    project = (meta or {}).get("project")
    parts = [f"{project} 作業状況" if project else "作業状況", period_label(meta or {})]
    return " ".join(p for p in parts if p)


def summary_text(rows: list[dict], meta: dict, url: str | None = None) -> str:
    start, end = _window(meta)
    merged = sum(1 for r in rows if r["status"] == "merged"
                 and _in_window(r["pr"].get("mergedAt"), start, end))
    open_prs = sum(1 for r in rows if r["status"] == "open")
    no_pr = sum(1 for r in rows if r["status"] == "no-pr")
    days = meta.get("days")
    span = f"直近 {days} 日" if days else "期間"
    lines = [f"{span}（{period_label(meta)}）: "
             f"マージ {merged} 件・Open の PR {open_prs} 件・PR のない issue {no_pr} 件", ""]
    actions = [r for r in rows if r.get("action")]
    if actions:
        lines.append("対応が必要なもの")
        for r in actions:
            label = row_label(r)
            # A full-width closing paren already separates the label visually.
            sep = "" if label.endswith("）") else " "
            lines.append(f"- {label}{sep}{r['action']}")
    else:
        lines.append("対応が必要なものはありません")
    if url:
        lines += ["", url]
    return "\n".join(lines)


def render_html(template: str, rows, meta, turns, inline=False,
                no_conversations=False) -> str:
    data = {
        "meta": meta,
        "rows": rows,
        "conversations": not no_conversations,
        "turnsUrl": None if (no_conversations or inline) else "turns.json",
        "turns": turns if (inline and not no_conversations) else None,
    }
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    title = html.escape(page_title(meta))
    return template.replace(TITLE_PLACEHOLDER, title).replace(PLACEHOLDER, payload)


# ----------------------------------------------------------------------
# collect
# ----------------------------------------------------------------------

def run_cmd(args: list[str]) -> str:
    res = subprocess.run(args, capture_output=True, text=True, encoding="utf-8")
    if res.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} failed: {res.stderr.strip()}")
    return res.stdout


def _worktree_paths(porcelain: str) -> list[str]:
    return [line[len("worktree "):].strip() for line in porcelain.splitlines()
            if line.startswith("worktree ")]


def session_dirs(root: Path, worktrees: list[str], projects_root: Path) -> list[Path]:
    """Transcript dirs for the project root and its worktrees."""
    names = {_common.encode_claude_project_path(root)}
    names.update(_common.encode_claude_project_path(w) for w in worktrees)
    prefix = _common.encode_claude_project_path(root) + "--claude-worktrees-"
    if projects_root.is_dir():
        names.update(d.name for d in projects_root.iterdir() if d.name.startswith(prefix))
    return [projects_root / n for n in sorted(names) if (projects_root / n).is_dir()]


def collect(root: Path, out_dir: Path, start, end, now, runner=run_cmd,
            projects_root: Path | None = None, exclude_session: str | None = None,
            repo: str | None = None, days: int | None = None, stale_days: int = 7,
            exclude_compact: bool = False) -> Path:
    repo_args = ["--repo", repo] if repo else []
    issues = json.loads(runner(["gh", "issue", "list", "--state", "all", "--limit", "500",
                                "--json", ISSUE_FIELDS] + repo_args))
    prs = json.loads(runner(["gh", "pr", "list", "--state", "all", "--limit", "500",
                             "--json", PR_FIELDS] + repo_args))

    def git(*args):
        try:
            return runner(["git", "-C", str(root), *args])
        except Exception:
            return ""

    worktrees = _worktree_paths(git("worktree", "list", "--porcelain"))
    refs = git("for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes").split()
    local = [r[len("refs/heads/"):] for r in refs if r.startswith("refs/heads/")]
    remote = [r[len("refs/remotes/"):] for r in refs
              if r.startswith("refs/remotes/") and not r.endswith("/HEAD")]

    projects_root = projects_root or Path.home() / ".claude" / "projects"
    turns = []
    for d in session_dirs(root, worktrees, projects_root):
        for jf in sorted(d.glob("*.jsonl")):
            if exclude_session and jf.stem == exclude_session:
                continue
            for t in parse_session(_iter_jsonl(jf), jf.stem, exclude_compact):
                if _in_window(t["ts"], start, end):
                    turns.append(t)

    active = set()
    for t in turns:
        active.update(t["refs"])
        n = branch_number(t.get("branch"))
        if n is not None:
            active.add(n)

    rows = build_rows(issues, prs, local, remote, active, start, end, now, stale_days)
    assigned = assign_turns(rows, turns)
    attach_stats(rows, assigned)

    meta = {"project": root.name, "root": str(root), "repo": repo,
            "start": start.isoformat(), "end": end.isoformat(), "days": days,
            "generated_at": now.isoformat(), "excluded_session": exclude_session,
            "exclude_compact": exclude_compact}
    out_dir.mkdir(parents=True, exist_ok=True)
    _write_json(out_dir / "rows.json", {"meta": meta, "rows": rows})
    _write_json(out_dir / "turns.json", assigned)
    return out_dir


def _write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


# ----------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------

def reports_dir(project: str) -> Path:
    return _common.data_dir() / "reports" / project


def _cmd_collect(args) -> int:
    project, root = _common.get_project_info()
    now = datetime.now().astimezone()
    if args.since:
        since = date.fromisoformat(args.since)
        start = datetime(since.year, since.month, since.day, tzinfo=now.tzinfo)
        if args.until:
            u = date.fromisoformat(args.until)
            end = datetime(u.year, u.month, u.day, tzinfo=now.tzinfo) + timedelta(days=1)
        else:
            end = now
        days = None
    else:
        start, end, days = now - timedelta(days=args.days), now, args.days
    exclude = args.exclude_session or _common.detect_current_session_id() or None
    out = Path(args.out_dir) if args.out_dir else (
        reports_dir(project) / now.strftime("%y%m%d-%H%M%S"))
    try:
        collect(root, out, start, end, now, projects_root=(
            Path(args.projects_dir) if args.projects_dir else None),
            exclude_session=exclude, repo=args.repo, days=days,
            stale_days=args.stale_days, exclude_compact=args.exclude_compact_summaries)
    except RuntimeError as e:
        print(f"catch_up: {e}", file=sys.stderr)
        return 1
    print(out)
    return 0


def _cmd_annotate(args) -> int:
    d = Path(args.dir)
    data = _read_json(d / "rows.json")
    notes = json.loads(Path(args.file).read_text(encoding="utf-8") if args.file
                       else sys.stdin.read())
    unknown = annotate(data["rows"], notes)
    _write_json(d / "rows.json", data)
    if unknown:
        print(f"catch_up: unknown row ids: {', '.join(unknown)}", file=sys.stderr)
        return 1
    return 0


def _cmd_render(args) -> int:
    d = Path(args.dir)
    data = _read_json(d / "rows.json")
    turns = _read_json(d / "turns.json") if (d / "turns.json").is_file() else {}
    html = render_html(TEMPLATE_PATH.read_text(encoding="utf-8"), data["rows"],
                       data["meta"], turns, inline=args.inline,
                       no_conversations=args.no_conversations)
    (d / "index.html").write_text(html, encoding="utf-8")
    print(d / "index.html")
    return 0


def _cmd_summary(args) -> int:
    data = _read_json(Path(args.dir) / "rows.json")
    print(summary_text(data["rows"], data["meta"], url=args.url))
    return 0


def _cmd_artifact_url(args) -> int:
    project, _ = _common.get_project_info()
    path = reports_dir(project) / "artifact-url"
    if args.set:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(args.set.strip() + "\n", encoding="utf-8")
    elif path.is_file():
        print(path.read_text(encoding="utf-8").strip())
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Issue-centric catch-up report helper.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("collect")
    c.add_argument("--days", type=int, default=7)
    c.add_argument("--since")
    c.add_argument("--until")
    c.add_argument("--repo")
    c.add_argument("--exclude-session")
    c.add_argument("--out-dir")
    c.add_argument("--stale-days", type=int, default=7)
    c.add_argument("--projects-dir")
    c.add_argument("--exclude-compact-summaries", action="store_true",
                   help="Do not treat /compact summaries as prompts.")
    c.set_defaults(func=_cmd_collect)

    a = sub.add_parser("annotate")
    a.add_argument("dir")
    a.add_argument("--file")
    a.set_defaults(func=_cmd_annotate)

    r = sub.add_parser("render")
    r.add_argument("dir")
    r.add_argument("--no-conversations", action="store_true")
    r.add_argument("--inline", action="store_true",
                   help="Embed turns in the page (for opening the file locally).")
    r.set_defaults(func=_cmd_render)

    s = sub.add_parser("summary")
    s.add_argument("dir")
    s.add_argument("--url")
    s.set_defaults(func=_cmd_summary)

    u = sub.add_parser("artifact-url")
    u.add_argument("--set")
    u.set_defaults(func=_cmd_artifact_url)

    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
