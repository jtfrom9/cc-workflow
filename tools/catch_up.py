#!/usr/bin/env python3
"""catch_up — collect GitHub issue/PR status and related Claude Code turns.

The ``catch-up`` skill runs this to build an issue-centric overview of recent
work. Only deterministic steps live here; deciding what needs attention is
Claude's job (it fills in ``action`` / ``note`` via ``annotate``).

Stages::

    catch_up.py collect [--days N | --since YYYY-MM-DD [--until YYYY-MM-DD]]
                        [--repo owner/name] [--exclude-session SID] [--out-dir DIR]
        -> DIR/rows.json   one row per issue / issue-less work, status, links, flags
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
from datetime import date, datetime, timedelta, timezone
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
             "url,isDraft,mergeable,closingIssuesReferences,mergeCommit")
# Commits of recently merged PRs, to spot rebase merges. ``gh pr list --json
# commits`` also pulls authors and exceeds GraphQL's node limit, so ask for
# just what is needed.
PR_COMMITS_QUERY = (
    "query($owner:String!,$name:String!){repository(owner:$owner,name:$name){"
    "pullRequests(states:MERGED,first:100,orderBy:{field:UPDATED_AT,direction:DESC}){"
    "nodes{number commits(first:100){nodes{commit{messageHeadline authoredDate}}}}}}}")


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


STATUSES = ("noissue", "open", "progress", "closed")
TITLE_LIMIT = 60


def _issue_view(i: dict) -> dict:
    return {k: i.get(k) for k in ("number", "title", "url", "state", "stateReason",
                                  "createdAt", "closedAt")}


def _link(kind, **kw) -> dict:
    """One entry of a row's PR / branch / commit timeline."""
    item = {"kind": kind, "pr": None, "url": None, "state": None, "branch": None,
            "sha": None, "subject": None, "date": None, "merged": False, "unpushed": False}
    item.update(kw)
    return item


def _pr_link(p: dict) -> dict:
    return _link("pr", pr=p["number"], url=p.get("url"), state=p.get("state"),
                 branch=p.get("headRefName"), date=p.get("createdAt"),
                 merged=p.get("state") == "MERGED")


def _branch_link(branch: str, remote_names: set, merged: bool, date=None) -> dict:
    # A branch merged into trunk is done even if it was never pushed.
    return _link("branch", branch=branch, date=date, merged=merged,
                 unpushed=not merged and branch not in remote_names)


def _commit_link(c: dict) -> dict:
    return _link("commit", sha=c.get("sha"), subject=c.get("subject"), date=c.get("date"),
                 unpushed=bool(c.get("unpushed")))


def _by_date(links: list[dict]) -> list[dict]:
    # Entries without a date go last; ties keep their insertion order.
    return sorted(links, key=lambda x: (_parse_ts(x.get("date")) is None,
                                        _parse_ts(x.get("date")) or datetime.min))


# ----------------------------------------------------------------------
# Trunk history
# ----------------------------------------------------------------------

LOG_FORMAT = "%H%x1f%cI%x1f%aI%x1f%s%x1f%b%x1e"
_MERGE_BRANCH_RE = re.compile(r"^Merge branch '([^']+)'")


def parse_log(text: str) -> list[dict]:
    """Records of ``git log --format=LOG_FORMAT`` output."""
    out = []
    for rec in (text or "").split("\x1e"):
        parts = rec.strip("\n").split("\x1f")
        if len(parts) == 5:
            out.append({"sha": parts[0], "date": parts[1], "author_date": parts[2],
                        "subject": parts[3], "body": parts[4].strip()})
    return out


def _utc_key(ts):
    dt = _parse_ts(ts)
    return dt.astimezone(timezone.utc).isoformat() if dt else None


def _pr_merge_oids(prs) -> set[str]:
    return {(p.get("mergeCommit") or {}).get("oid") for p in prs} - {None}


def direct_commits(records, prs, unpushed) -> list[dict]:
    """Trunk commits made directly, not through a PR.

    ``records`` are first-parent, non-merge trunk commits. Commits a PR
    produced are dropped: its merge / squash commit (``mergeCommit``) and
    rebased copies of its commits (same subject and author date).
    """
    merge_oids = _pr_merge_oids(prs)
    rebased = {(c.get("messageHeadline"), _utc_key(c.get("authoredDate")))
               for p in prs for c in p.get("commits") or []}
    out = []
    for r in records:
        if r["sha"] in merge_oids or (r["subject"], _utc_key(r["author_date"])) in rebased:
            continue
        out.append({"sha": r["sha"][:7], "date": r["date"], "subject": r["subject"],
                    "refs": sorted(extract_refs(r["subject"] + "\n" + r["body"])),
                    "unpushed": r["sha"] in unpushed})
    return out


def merged_branch_names(records, prs) -> dict[str, str]:
    """Branch -> merge date for trunk merge commits that no PR made."""
    merge_oids = _pr_merge_oids(prs)
    out: dict[str, str] = {}
    for r in records:
        m = _MERGE_BRANCH_RE.match(r["subject"])
        if m and r["sha"] not in merge_oids:
            out.setdefault(m.group(1), r["date"])
    return out


def _in_window(ts, start, end) -> bool:
    dt = _parse_ts(ts)
    return dt is not None and start <= dt < end


def _pr_flags(plist: list[dict]) -> list[str]:
    flags = []
    open_prs = [p for p in plist if p["state"] == "OPEN"]
    if open_prs:
        flags.append("pr-open")
        if any(p.get("mergeable") == "CONFLICTING" for p in open_prs):
            flags.append("conflict")
    return flags


def _row(rid, kind, issue, title, links, status, start, end, flags, age=None) -> dict:
    return {"id": rid, "kind": kind, "issue": issue, "title": title, "links": links,
            "status": status, "start": start, "end": end, "age_days": age,
            "flags": flags, "action": "", "note": ""}


def build_rows(issues, prs, local_branches, remote_branches, active, start, end,
               now, stale_days, commits=(), merged=frozenset(), branch_dates=None,
               history=None) -> list[dict]:
    """One row per issue (with all its PRs, branches and commits) plus one per unlinked PR.

    ``links`` is the row's timeline: PRs, branches without a PR (existing
    ones, plus deleted ones known from ``history``: branch -> merge date of
    a non-PR merge) and direct trunk ``commits``. An open issue is
    ``progress`` once that timeline is non-empty and ``open`` otherwise.
    A row is kept when it is still open, was updated inside the window, or
    one of its numbers appears in ``active``.
    """
    branch_dates = branch_dates or {}
    history = history or {}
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
    all_branches = [b for b in dict.fromkeys(list(local_branches) + sorted(remote_names))
                    if b not in TRUNK_BRANCHES]
    pr_heads = {x.get("headRefName") for x in prs}

    def age_of(created):
        dt = _parse_ts(created)
        return (now - dt).days if dt else None

    def keep(open_, updated, numbers):
        return open_ or any(_in_window(u, start, end) for u in updated) or numbers & active

    rows = []
    for iss in issues:
        n = iss["number"]
        plist = sorted(by_issue.get(n, []), key=lambda x: x.get("createdAt") or "")
        open_ = iss["state"] == "OPEN"
        updated = [x.get("updatedAt") for x in [iss] + plist]
        if not keep(open_, updated, {n} | {x["number"] for x in plist}):
            continue
        row_links = [_pr_link(p) for p in plist]
        row_links += [_branch_link(b, remote_names, b in merged or b in history,
                                   branch_dates.get(b) or history.get(b))
                      for b in all_branches if branch_number(b) == n and b not in pr_heads]
        row_links += [_branch_link(b, remote_names, True, d) for b, d in history.items()
                      if branch_number(b) == n and b not in pr_heads
                      and b not in all_branches]
        row_links += [_commit_link(c) for c in commits if n in (c.get("refs") or [])]
        row_links = _by_date(row_links)
        flags = []
        if open_:
            status = "progress" if row_links else "open"
            if any(p["state"] == "MERGED" for p in plist) and \
                    not any(p["state"] == "OPEN" for p in plist):
                flags.append("merged-but-issue-open")
            flags += _pr_flags(plist)
            if any(x["kind"] == "branch" and x["unpushed"] for x in row_links):
                flags.append("branch-local-only")
        else:
            status = "closed"
        age = age_of(iss.get("createdAt"))
        if open_ and age is not None and age >= stale_days:
            flags.append("long-open")
        rows.append(_row(f"i{n}", "issue", _issue_view(iss), iss.get("title") or "",
                         row_links, status, iss.get("createdAt"), iss.get("closedAt"),
                         flags, age))

    for p in unlinked:
        open_ = p["state"] == "OPEN"
        if not keep(open_, [p.get("updatedAt")], {p["number"]}):
            continue
        age = age_of(p.get("createdAt"))
        flags = _pr_flags([p])
        if open_ and age is not None and age >= stale_days:
            flags.append("long-open")
        rows.append(_row(f"p{p['number']}", "pr", None, p.get("title") or "",
                         [_pr_link(p)], "noissue" if open_ else "closed",
                         p.get("createdAt"), p.get("mergedAt") or p.get("closedAt"),
                         flags, age=age))
    rows.sort(key=lambda r: r["start"] or "")
    return rows


def _row_numbers(row: dict) -> set[int]:
    nums = {x["pr"] for x in row.get("links", []) if x.get("pr")}
    if row.get("issue"):
        nums.add(row["issue"]["number"])
    return nums


def _row_branches(row: dict) -> set[str]:
    return {x["branch"] for x in row.get("links", [])
            if x.get("branch") and x["branch"] not in TRUNK_BRANCHES}


def _turn_item(t: dict, basis: list[str]) -> dict:
    item = {k: v for k, v in t.items() if k != "refs"}
    item["basis"] = basis
    return item


def _turn_key(t: dict) -> tuple:
    return (t.get("session"), t.get("ts"), t.get("prompt"))


def assign_turns(rows: list[dict], turns: list[dict]) -> dict[str, list[dict]]:
    """Map row id -> turns related by branch match and/or number mention."""
    out: dict[str, list[dict]] = {}
    for row in rows:
        nums = _row_numbers(row)
        branches = _row_branches(row)
        issue_no = row["issue"]["number"] if row.get("issue") else None
        picked = []
        for t in turns:
            basis = []
            b = t.get("branch")
            if b in branches or (issue_no is not None and b not in TRUNK_BRANCHES
                                 and branch_number(b) == issue_no):
                basis.append("branch")
            if nums & set(t.get("refs") or []):
                basis.append("mention")
            if basis:
                picked.append(_turn_item(t, basis))
        if picked:
            out[row["id"]] = sorted(picked, key=lambda x: x.get("ts") or "")
    return out


def _first_line(text: str) -> str:
    line = (text or "").strip().split("\n", 1)[0].strip()
    return line if len(line) <= TITLE_LIMIT else line[: TITLE_LIMIT - 1] + "…"


def issueless_rows(rows, turns, assigned, local_branches, remote_branches, merged,
                   branch_dates=None):
    """Rows for work without an issue: feature branches and trunk conversations.

    A non-trunk branch that no row covers becomes a ``b:<branch>`` row with
    every turn on it. Turns still unassigned after that are split per session
    into runs of consecutive turns, each a ``t-<session>-<k>`` row titled by
    its first prompt line. Returns ``(new_rows, new_assigned)``.
    """
    covered = set()
    numbers = set()
    for row in rows:
        covered |= _row_branches(row)
        numbers |= _row_numbers(row)
    remote_names = {r.split("/", 1)[1] for r in remote_branches if "/" in r}
    existing = set(local_branches) | remote_names

    new_rows: list[dict] = []
    new_assigned: dict[str, list[dict]] = {}
    by_branch: dict[str, list[dict]] = {}
    for t in sorted(turns, key=lambda x: x.get("ts") or ""):
        b = t.get("branch")
        if not b or b in TRUNK_BRANCHES or b in covered or branch_number(b) in numbers:
            continue
        by_branch.setdefault(b, []).append(t)
    for b, ts in by_branch.items():
        flags = []
        if b not in existing:
            status = "closed"
            flags.append("branch-gone")
        elif b in merged:
            status = "closed"
        else:
            status = "noissue"
            if b not in remote_names:
                flags.append("branch-local-only")
        rid = f"b:{b}"
        date = (branch_dates or {}).get(b) or ts[0].get("ts")
        link = _branch_link(b, remote_names, b in merged, date)
        if b not in existing:
            link["unpushed"] = False
        new_rows.append(_row(rid, "branch", None, b, [link],
                             status, ts[0].get("ts"), ts[-1].get("ts"), flags))
        new_assigned[rid] = [_turn_item(t, ["branch"]) for t in ts]

    taken = {_turn_key(t) for lst in list(assigned.values()) + list(new_assigned.values())
             for t in lst}
    sessions: dict[str, list[dict]] = {}
    for t in turns:
        sessions.setdefault(t.get("session") or "", []).append(t)
    for sid in sorted(sessions):
        k = 0
        run: list[dict] = []

        def flush():
            nonlocal k, run
            if run:
                k += 1
                rid = f"t-{sid[:8]}-{k}"
                new_rows.append(_row(rid, "talk", None, _first_line(run[0].get("prompt")),
                                     [], "noissue", run[0].get("ts"), run[-1].get("ts"), []))
                new_assigned[rid] = [_turn_item(t, ["session"]) for t in run]
            run = []

        for t in sorted(sessions[sid], key=lambda x: x.get("ts") or ""):
            if _turn_key(t) in taken:
                flush()
            else:
                run.append(t)
        flush()
    return new_rows, new_assigned


def _by_session(ts: list[dict]) -> dict[str, list[dict]]:
    """Group turns by session, each group in time order, groups by first turn."""
    groups: dict[str, list[dict]] = {}
    for t in sorted(ts, key=lambda x: x.get("ts") or ""):
        groups.setdefault(t.get("session") or "", []).append(t)
    return groups


def _span(ts: list[dict]) -> dict:
    return {"turns": len(ts), "first": ts[0].get("ts"), "last": ts[-1].get("ts")}


def session_summaries(turns: list[dict]) -> dict[str, dict]:
    """Per session over all collected turns: title (first prompt line) and span."""
    return {sid: {"title": _first_line(ts[0].get("prompt")), **_span(ts)}
            for sid, ts in _by_session(turns).items()}


def _totals(ts: list[dict]) -> dict:
    return {"turns": len(ts),
            "max_ctx": max((t["ctx"] for t in ts), default=0),
            "input": sum(t.get("input", 0) for t in ts),
            "output": sum(t["output"] for t in ts),
            "first": min((t["ts"] for t in ts if t.get("ts")), default=None),
            "last": max((t["ts"] for t in ts if t.get("ts")), default=None)}


def _stats(ts: list[dict]) -> dict:
    """Row totals plus the same totals per session (``sessions``)."""
    return {**_totals(ts),
            "sessions": [{"id": sid, **_totals(g)} for sid, g in _by_session(ts).items()]}


def attach_stats(rows: list[dict], assigned: dict[str, list[dict]]) -> None:
    for row in rows:
        row["stats"] = _stats(assigned.get(row["id"], []))


def annotate(rows: list[dict], notes: dict, turns: dict | None = None) -> list[str]:
    """Apply ``{row_id: {action, note, title, status, merge}}``.

    ``merge`` moves the row's turns into the named row and drops the row.
    Returns ids (row or merge target) that matched no row; raises
    ``ValueError`` for an unknown status.
    """
    turns = turns if turns is not None else {}
    index = {r["id"]: r for r in rows}
    unknown = []
    for rid, vals in notes.items():
        row = index.get(rid)
        if row is None:
            unknown.append(rid)
            continue
        status = vals.get("status")
        if status is not None and status not in STATUSES:
            raise ValueError(f"{rid}: unknown status {status!r}")
        for key in ("action", "note", "title", "status"):
            if key in vals:
                row[key] = vals[key] or ""
        target_id = vals.get("merge")
        if not target_id:
            continue
        target = index.get(target_id)
        if target is None or target is row:
            unknown.append(target_id)
            continue
        merged = sorted(turns.get(target_id, []) + turns.pop(rid, []),
                        key=lambda x: x.get("ts") or "")
        turns[target_id] = merged
        target["stats"] = _stats(merged)
        if merged and target["kind"] in ("talk", "branch"):
            target["start"] = merged[0].get("ts")
            target["end"] = merged[-1].get("ts")
        rows.remove(row)
        del index[rid]
    return unknown


# ----------------------------------------------------------------------
# Output
# ----------------------------------------------------------------------

def row_label(row: dict) -> str:
    if row.get("issue"):
        return f"#{row['issue']['number']}"
    if row.get("kind") == "pr":
        return f"#{row['links'][0]['pr']}"
    return f"「{row.get('title') or row['id']}」"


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
    count = {k: sum(1 for r in rows if r["status"] == k) for k in STATUSES}
    days = meta.get("days")
    span = f"直近 {days} 日" if days else "期間"
    lines = [f"{span}（{period_label(meta)}）: "
             f"Progress {count['progress']} 件・Open {count['open']} 件・"
             f"NoIssue {count['noissue']} 件・Close {count['closed']} 件", ""]
    actions = [r for r in rows if r.get("action")]
    if actions:
        lines.append("対応が必要なもの")
        for r in actions:
            label = row_label(r)
            # A full-width closing bracket already separates the label visually.
            sep = "" if label.endswith(("）", "」")) else " "
            lines.append(f"- {label}{sep}{r['action']}")
    else:
        lines.append("対応が必要なものはありません")
    if url:
        lines += ["", url]
    return "\n".join(lines)


def render_html(template: str, rows, meta, turns, inline=False,
                no_conversations=False) -> str:
    if no_conversations and meta.get("sessions"):
        # Session titles are prompt text; keep only their times.
        meta = {**meta, "sessions": {sid: {k: v for k, v in s.items() if k != "title"}
                                     for sid, s in meta["sessions"].items()}}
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


def attach_pr_commits(prs: list[dict], repo: str | None, runner) -> None:
    """Fill ``commits`` of recently merged PRs; leave them empty on failure."""
    try:
        if not repo:
            view = json.loads(runner(["gh", "repo", "view", "--json", "nameWithOwner"]))
            repo = view["nameWithOwner"]
        owner, name = repo.split("/", 1)
        data = json.loads(runner(["gh", "api", "graphql", "-f", f"query={PR_COMMITS_QUERY}",
                                  "-F", f"owner={owner}", "-F", f"name={name}"]))
        nodes = data["data"]["repository"]["pullRequests"]["nodes"]
    except (RuntimeError, KeyError, TypeError, ValueError):
        return
    by_number = {p["number"]: p for p in prs}
    for node in nodes:
        p = by_number.get(node.get("number"))
        if p is not None:
            p["commits"] = [c["commit"] for c in node["commits"]["nodes"]]


def collect(root: Path, out_dir: Path, start, end, now, runner=run_cmd,
            projects_root: Path | None = None, exclude_session: str | None = None,
            repo: str | None = None, days: int | None = None, stale_days: int = 7,
            exclude_compact: bool = False) -> Path:
    repo_args = ["--repo", repo] if repo else []
    issues = json.loads(runner(["gh", "issue", "list", "--state", "all", "--limit", "500",
                                "--json", ISSUE_FIELDS] + repo_args))
    prs = json.loads(runner(["gh", "pr", "list", "--state", "all", "--limit", "500",
                             "--json", PR_FIELDS] + repo_args))
    attach_pr_commits(prs, repo, runner)

    def git(*args):
        try:
            return runner(["git", "-C", str(root), *args])
        except Exception:
            return ""

    worktrees = _worktree_paths(git("worktree", "list", "--porcelain"))
    local, remote, tip_dates = [], [], {}
    for line in git("for-each-ref", "--format=%(refname)%09%(committerdate:iso-strict)",
                    "refs/heads", "refs/remotes").splitlines():
        ref, _, when = line.strip().partition("\t")
        if ref.startswith("refs/heads/"):
            local.append(ref[len("refs/heads/"):])
            tip_dates[local[-1]] = when or None
        elif ref.startswith("refs/remotes/") and not ref.endswith("/HEAD"):
            remote.append(ref[len("refs/remotes/"):])
    merged = set()
    for r in git("for-each-ref", "--merged", "HEAD", "--format=%(refname)",
                 "refs/heads", "refs/remotes").split():
        for prefix in ("refs/heads/", "refs/remotes/"):
            if r.startswith(prefix):
                name = r[len(prefix):]
                merged.add(name.split("/", 1)[1] if prefix == "refs/remotes/" else name)

    # Trunk history: direct commits (first parent, no merges) and non-PR merges.
    unpushed = set(git("log", "--format=%H", "@{u}..HEAD").split())
    commits = direct_commits(
        parse_log(git("log", "--first-parent", "--no-merges", "-n", "1000",
                      f"--format={LOG_FORMAT}", "HEAD")), prs, unpushed)
    history = merged_branch_names(
        parse_log(git("log", "--first-parent", "--merges", "-n", "1000",
                      f"--format={LOG_FORMAT}", "HEAD")), prs)

    # A branch's date is its first commit not on trunk, else its tip.
    branch_dates = {}
    for b in local:
        if b in TRUNK_BRANCHES:
            continue
        first = git("log", "--reverse", "--format=%cI", f"HEAD..{b}").split()
        branch_dates[b] = first[0] if first else tip_dates.get(b)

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

    rows = build_rows(issues, prs, local, remote, active, start, end, now, stale_days,
                      commits=commits, merged=merged, branch_dates=branch_dates,
                      history=history)
    assigned = assign_turns(rows, turns)
    extra, extra_assigned = issueless_rows(rows, turns, assigned, local, remote, merged,
                                           branch_dates)
    rows += extra
    assigned.update(extra_assigned)
    attach_stats(rows, assigned)

    meta = {"project": root.name, "root": str(root), "repo": repo,
            "start": start.isoformat(), "end": end.isoformat(), "days": days,
            "generated_at": now.isoformat(), "excluded_session": exclude_session,
            "exclude_compact": exclude_compact, "sessions": session_summaries(turns)}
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
    turns_path = d / "turns.json"
    turns = _read_json(turns_path) if turns_path.is_file() else {}
    try:
        unknown = annotate(data["rows"], notes, turns)
    except ValueError as e:
        print(f"catch_up: {e}", file=sys.stderr)
        return 1
    _write_json(d / "rows.json", data)
    if turns_path.is_file():
        _write_json(turns_path, turns)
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
