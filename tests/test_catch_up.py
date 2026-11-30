#!/usr/bin/env python3
"""Unit tests for ``tools/catch_up.py``.

Inputs are small in-memory transcripts and canned ``gh`` / ``git`` output;
``gh`` is never actually invoked (the command runner is replaced).

Run from the repo root::

    python3 -m unittest discover -s tests
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import catch_up as cu  # noqa: E402
from _common import encode_claude_project_path  # noqa: E402

UTC = timezone.utc
START = datetime(2026, 11, 23, tzinfo=UTC)
END = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
NOW = END


# ----------------------------------------------------------------------
# Transcript fixtures
# ----------------------------------------------------------------------

def user(text, ts, branch="main", **extra):
    obj = {"type": "user", "timestamp": ts, "gitBranch": branch, "sessionId": "s1",
           "isSidechain": False, "message": {"role": "user", "content": text}}
    obj.update(extra)
    return obj


def tool_result(ts, branch="main"):
    return user([{"type": "tool_result", "content": "out"}], ts, branch)


def assistant(blocks, ts, msg_id, usage=None, branch="main", **extra):
    msg = {"role": "assistant", "id": msg_id, "content": blocks}
    if usage is not None:
        msg["usage"] = usage
    obj = {"type": "assistant", "timestamp": ts, "gitBranch": branch, "sessionId": "s1",
           "isSidechain": False, "message": msg}
    obj.update(extra)
    return obj


def usage(inp, read, create, out):
    return {"input_tokens": inp, "cache_read_input_tokens": read,
            "cache_creation_input_tokens": create, "output_tokens": out}


def text(t):
    return {"type": "text", "text": t}


# ----------------------------------------------------------------------
# GitHub fixtures
# ----------------------------------------------------------------------

def issue(n, state="OPEN", created="2026-11-25T00:00:00Z", updated=None, closed=None,
          title=None, reason=""):
    return {"number": n, "title": title or f"issue {n}", "state": state,
            "stateReason": reason, "createdAt": created,
            "updatedAt": updated or created, "closedAt": closed,
            "url": f"https://github.com/o/r/issues/{n}"}


def pr(n, branch, state="OPEN", created="2026-11-26T00:00:00Z", merged=None,
       closed=None, updated=None, closes=(), title=None, mergeable="MERGEABLE",
       merge_oid=None, commits=()):
    return {"number": n, "title": title or f"pr {n}", "state": state,
            "mergeCommit": {"oid": merge_oid} if merge_oid else None,
            "commits": [{"messageHeadline": h, "authoredDate": d} for h, d in commits],
            "headRefName": branch, "createdAt": created, "mergedAt": merged,
            "closedAt": closed or merged, "updatedAt": updated or merged or created,
            "url": f"https://github.com/o/r/pull/{n}", "isDraft": False,
            "mergeable": mergeable,
            "closingIssuesReferences": [{"number": c} for c in closes]}


def by_id(rows):
    return {r["id"]: r for r in rows}


# ----------------------------------------------------------------------
# Reference extraction
# ----------------------------------------------------------------------

class RefTests(unittest.TestCase):
    def test_hash_issues_and_pull_urls(self):
        t = "see #12, https://github.com/o/r/issues/34 and o/r/pull/56"
        self.assertEqual(cu.extract_refs(t), {12, 34, 56})

    def test_html_entities_and_words_are_not_refs(self):
        self.assertEqual(cu.extract_refs("&#123; abc#45 #x"), set())

    def test_branch_number(self):
        self.assertEqual(cu.branch_number("feature/338-add-thing"), 338)
        self.assertEqual(cu.branch_number("auto/issue-12-slug"), 12)
        self.assertEqual(cu.branch_number("42-fix"), 42)
        self.assertIsNone(cu.branch_number("codex/fix-docs"))
        self.assertIsNone(cu.branch_number("v2-rewrite"))
        self.assertIsNone(cu.branch_number(None))


# ----------------------------------------------------------------------
# Prompt / session parsing
# ----------------------------------------------------------------------

class PromptTextTests(unittest.TestCase):
    def test_plain_prompt(self):
        self.assertEqual(cu.prompt_text(user("hello", "t")), "hello")

    def test_noise_is_none(self):
        for obj in (
            tool_result("t"),
            user("x", "t", isMeta=True),
            user("x", "t", isSidechain=True),
            user("<local-command-stdout>ok</local-command-stdout>", "t"),
            user("<system-reminder>only a reminder</system-reminder>", "t"),
            user("   ", "t"),
        ):
            self.assertIsNone(cu.prompt_text(obj), obj)

    def test_system_reminder_is_stripped(self):
        obj = user([text("<system-reminder>ctx</system-reminder>\nfix #3")], "t")
        self.assertEqual(cu.prompt_text(obj), "fix #3")

    def test_slash_command_becomes_command_line(self):
        raw = ("<command-message>catch-up</command-message>\n"
               "<command-name>/cc-workflow:catch-up</command-name>\n"
               "<command-args>3日分</command-args>")
        self.assertEqual(cu.prompt_text(user(raw, "t")), "/cc-workflow:catch-up 3日分")


class ParseSessionTests(unittest.TestCase):
    def objs(self):
        return [
            user("implement #22", "2026-11-28T00:00:00Z", branch="feature/22-x"),
            assistant([{"type": "thinking", "thinking": "hmm"}, text("on it")],
                      "2026-11-28T00:00:01Z", "m1", usage(10, 100, 5, 7),
                      branch="feature/22-x"),
            # Same message id split across records: usage must count once.
            assistant([{"type": "tool_use", "name": "Bash"}],
                      "2026-11-28T00:00:02Z", "m1", usage(10, 100, 5, 7),
                      branch="feature/22-x"),
            tool_result("2026-11-28T00:00:03Z", branch="feature/22-x"),
            assistant([text("done, opened pull/43")], "2026-11-28T00:00:04Z", "m2",
                      usage(1, 200, 20, 30), branch="feature/22-x"),
            assistant([text("sidechain")], "2026-11-28T00:00:05Z", "m9",
                      usage(1, 1, 1, 999), isSidechain=True),
            user("thanks", "2026-11-28T01:00:00Z", branch="main"),
            assistant([text("np")], "2026-11-28T01:00:01Z", "m3", usage(1, 2, 3, 4)),
        ]

    def test_turn_boundaries_and_text(self):
        turns = cu.parse_session(self.objs(), "s1")
        self.assertEqual(len(turns), 2)
        t0 = turns[0]
        self.assertEqual(t0["prompt"], "implement #22")
        self.assertEqual(t0["answer"], "on it\n\ndone, opened pull/43")
        self.assertEqual(t0["branch"], "feature/22-x")
        self.assertEqual(t0["ts"], "2026-11-28T00:00:00Z")
        self.assertEqual(t0["session"], "s1")
        self.assertEqual(t0["refs"], [22, 43])

    def test_ctx_is_last_usage_total_and_output_dedupes_message_ids(self):
        t0 = cu.parse_session(self.objs(), "s1")[0]
        self.assertEqual(t0["ctx"], 1 + 200 + 20 + 30)
        self.assertEqual(t0["output"], 7 + 30)
        # Input is summed over every API call (unique message id) in the turn.
        self.assertEqual(t0["input"], (10 + 100 + 5) + (1 + 200 + 20))

    def compacted(self):
        summary = user("This session is being continued from a previous conversation. "
                       "Worked on #274 and #275.", "2026-11-28T02:00:00Z",
                       isCompactSummary=True, isVisibleInTranscriptOnly=True)
        return [
            user("fix #22", "2026-11-28T00:00:00Z"),
            assistant([text("working")], "2026-11-28T00:00:01Z", "m1", usage(1, 900, 0, 10)),
            summary,
            assistant([text("continuing")], "2026-11-28T02:00:01Z", "m2", usage(1, 50, 0, 20)),
        ]

    def test_compact_summary_is_a_turn_by_default(self):
        turns = cu.parse_session(self.compacted(), "s1")
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[1]["refs"], [274, 275])

    def test_compact_summary_can_be_excluded(self):
        turns = cu.parse_session(self.compacted(), "s1", exclude_compact=True)
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["prompt"], "fix #22")
        self.assertEqual(turns[0]["answer"], "working\n\ncontinuing")
        self.assertEqual(turns[0]["refs"], [22])
        self.assertEqual(turns[0]["output"], 30)

    def test_turn_without_usage(self):
        turns = cu.parse_session([user("hi", "2026-11-28T00:00:00Z")], "s1")
        self.assertEqual((turns[0]["ctx"], turns[0]["output"], turns[0]["input"]), (0, 0, 0))


# ----------------------------------------------------------------------
# Rows and flags
# ----------------------------------------------------------------------

class LinkTests(unittest.TestCase):
    def test_link_priority(self):
        issues = [issue(5), issue(6), issue(7), issue(8)]
        prs = [
            # closingIssuesReferences beats branch number and title.
            pr(40, "feature/6-x", closes=[5], title="fix #7"),
            pr(41, "feature/6-y", title="fix #7"),
            pr(42, "chore", title="Fix #7 properly"),
            pr(43, "chore2", title="unrelated #99"),
        ]
        self.assertEqual(cu.link_prs(issues, prs), {40: 5, 41: 6, 42: 7, 43: None})


def link(kind, **kw):
    base = {"kind": kind, "pr": None, "url": None, "state": None, "branch": None,
            "sha": None, "subject": None, "date": None, "merged": False, "unpushed": False}
    base.update(kw)
    return base


class BuildRowsTests(unittest.TestCase):
    def build(self, issues, prs, local=(), remote=(), active=(), stale_days=7, commits=(),
              merged=(), branch_dates=None, history=None):
        return by_id(cu.build_rows(issues, prs, list(local), list(remote), set(active),
                                   START, END, NOW, stale_days, commits=list(commits),
                                   merged=set(merged), branch_dates=branch_dates or {},
                                   history=history or {}))

    def test_merged_pr_with_issue_still_open_is_progress(self):
        rows = self.build([issue(20)],
                          [pr(27, "feature/20-x", "MERGED", merged="2026-11-27T00:00:00Z")])
        r = rows["i20"]
        self.assertEqual(r["kind"], "issue")
        self.assertEqual(r["status"], "progress")
        self.assertEqual(r["title"], "issue 20")
        self.assertEqual(r["links"], [link("pr", pr=27, url="https://github.com/o/r/pull/27",
                                           state="MERGED", branch="feature/20-x",
                                           date="2026-11-26T00:00:00Z", merged=True)])
        self.assertIn("merged-but-issue-open", r["flags"])
        self.assertEqual(r["start"], "2026-11-25T00:00:00Z")
        self.assertIsNone(r["end"])
        self.assertEqual((r["action"], r["note"]), ("", ""))

    def test_open_pr_and_conflict(self):
        rows = self.build([issue(22)], [pr(43, "feature/22-x", mergeable="CONFLICTING")])
        self.assertEqual(rows["i22"]["status"], "progress")
        self.assertFalse(rows["i22"]["links"][0]["merged"])
        self.assertIn("pr-open", rows["i22"]["flags"])
        self.assertIn("conflict", rows["i22"]["flags"])
        self.assertNotIn("merged-but-issue-open", rows["i22"]["flags"])

    def test_issue_with_nothing_is_open(self):
        rows = self.build([issue(40, created="2026-11-28T00:00:00Z")], [])
        self.assertEqual(rows["i40"]["status"], "open")
        self.assertEqual(rows["i40"]["links"], [])
        self.assertEqual(rows["i40"]["flags"], [])

    def test_branches_without_pr_make_progress(self):
        rows = self.build([issue(36), issue(37)], [],
                          local=["feature/36-x", "feature/37-y", "main"],
                          remote=["origin/feature/37-y", "origin/main"],
                          branch_dates={"feature/36-x": "2026-11-27T00:00:00Z"})
        self.assertEqual(rows["i36"]["status"], "progress")
        self.assertEqual(rows["i36"]["links"], [link("branch", branch="feature/36-x",
                                                     date="2026-11-27T00:00:00Z",
                                                     unpushed=True)])
        self.assertIn("branch-local-only", rows["i36"]["flags"])
        self.assertEqual(rows["i37"]["status"], "progress")
        self.assertFalse(rows["i37"]["links"][0]["unpushed"])
        self.assertNotIn("branch-local-only", rows["i37"]["flags"])

    def test_branch_merged_without_pr(self):
        rows = self.build([issue(41), issue(42)], [], local=["feature/41-x"],
                          merged=["feature/41-x"],
                          history={"feature/42-y": "2026-11-29T00:00:00Z"})
        self.assertEqual(rows["i41"]["links"], [link("branch", branch="feature/41-x",
                                                     merged=True)])
        self.assertNotIn("branch-local-only", rows["i41"]["flags"])
        # A deleted branch is still known from its "Merge branch" commit.
        self.assertEqual(rows["i42"]["links"], [link("branch", branch="feature/42-y",
                                                     date="2026-11-29T00:00:00Z",
                                                     merged=True)])
        self.assertEqual(rows["i42"]["status"], "progress")

    def test_direct_commits_on_trunk_make_progress(self):
        c = {"sha": "abc1234", "date": "2026-11-29T00:00:00Z", "subject": "Tweak",
             "refs": [38], "unpushed": True}
        rows = self.build([issue(38, created="2026-11-28T00:00:00Z"), issue(39)], [],
                          commits=[c])
        self.assertEqual(rows["i38"]["status"], "progress")
        self.assertEqual(rows["i38"]["links"],
                         [link("commit", sha="abc1234", subject="Tweak",
                               date="2026-11-29T00:00:00Z", unpushed=True)])
        self.assertEqual(rows["i39"]["status"], "open")

    def test_links_in_time_order(self):
        rows = self.build([issue(9)], [
            pr(61, "feature/9-b", "OPEN", created="2026-11-27T00:00:00Z"),
            pr(60, "feature/9-a", "CLOSED", closed="2026-11-26T00:00:00Z"),
        ], local=["feature/9-a", "feature/9-c"], remote=["origin/feature/9-b"],
            branch_dates={"feature/9-c": "2026-11-28T00:00:00Z"},
            commits=[{"sha": "abc1234", "date": "2026-11-25T12:00:00Z", "subject": "s",
                      "refs": [9], "unpushed": False}])
        links = rows["i9"]["links"]
        self.assertEqual([(x["kind"], x["pr"], x["branch"], x["sha"]) for x in links],
                         [("commit", None, None, "abc1234"),
                          ("pr", 60, "feature/9-a", None),
                          ("pr", 61, "feature/9-b", None),
                          ("branch", None, "feature/9-c", None)])
        self.assertTrue(links[3]["unpushed"])

    def test_unpushed_branch_beside_merged_pr(self):
        rows = self.build([issue(20)],
                          [pr(27, "feature/20-x", "MERGED", merged="2026-11-27T00:00:00Z")],
                          local=["feature/20-x", "feature/20-remaining", "main"],
                          remote=["origin/main"])
        r = rows["i20"]
        self.assertIn("branch-local-only", r["flags"])
        # The merged PR's head (deleted on the remote) is not unpushed work.
        self.assertEqual([(x["branch"], x["unpushed"]) for x in r["links"]],
                         [("feature/20-x", False), ("feature/20-remaining", True)])

    def test_closed_issue(self):
        rows = self.build([issue(34, "CLOSED", updated="2026-11-29T00:00:00Z",
                                 closed="2026-11-29T00:00:00Z", reason="NOT_PLANNED")],
                          [], local=["feature/34-more"])
        self.assertEqual(rows["i34"]["status"], "closed")
        self.assertEqual(rows["i34"]["end"], "2026-11-29T00:00:00Z")
        self.assertEqual(rows["i34"]["flags"], [])

    def test_long_open(self):
        rows = self.build([issue(18, created="2026-11-18T00:00:00Z")], [])
        self.assertIn("long-open", rows["i18"]["flags"])
        self.assertEqual(rows["i18"]["age_days"], 12)
        rows = self.build([issue(19, created="2026-11-28T00:00:00Z")], [])
        self.assertNotIn("long-open", rows["i19"]["flags"])

    def test_unlinked_pr_gets_own_row(self):
        rows = self.build([], [pr(50, "chore/deps", "MERGED", merged="2026-11-29T00:00:00Z"),
                               pr(51, "chore/ci")])
        r = rows["p50"]
        self.assertEqual((r["kind"], r["issue"], r["title"]), ("pr", None, "pr 50"))
        self.assertEqual(r["status"], "closed")
        self.assertEqual(r["start"], "2026-11-26T00:00:00Z")
        self.assertEqual(r["end"], "2026-11-29T00:00:00Z")
        self.assertEqual(rows["p51"]["status"], "noissue")
        self.assertIn("pr-open", rows["p51"]["flags"])

    def test_window_filter_keeps_open_recent_and_active(self):
        old = dict(created="2026-10-01T00:00:00Z", updated="2026-10-02T00:00:00Z",
                   closed="2026-10-02T00:00:00Z")
        rows = self.build([issue(1, "CLOSED", **old), issue(2, "CLOSED", **old),
                           issue(3, "CLOSED", created="2026-10-01T00:00:00Z",
                                 updated="2026-11-29T00:00:00Z",
                                 closed="2026-11-29T00:00:00Z"),
                           issue(4, created="2026-10-01T00:00:00Z")],
                          [], active=[2])
        self.assertEqual(sorted(rows), ["i2", "i3", "i4"])


class GitLogTests(unittest.TestCase):
    LOG = ("aaaaaaaaaa\x1f2026-11-29T09:00:00+09:00\x1f2026-11-29T08:00:00+09:00\x1f"
           "Direct fix\x1fFixes #38\n\x1e\n"
           "bbbbbbbbbb\x1f2026-11-28T00:00:00Z\x1f2026-11-27T00:00:00Z\x1fFeature (#27)\x1f\x1e\n"
           "cccccccccc\x1f2026-11-28T00:00:00Z\x1f2026-11-26T10:00:00Z\x1fRebased one\x1f\x1e\n")

    def test_parse_log(self):
        recs = cu.parse_log(self.LOG)
        self.assertEqual([r["sha"] for r in recs], ["aaaaaaaaaa", "bbbbbbbbbb", "cccccccccc"])
        self.assertEqual(recs[0]["subject"], "Direct fix")
        self.assertEqual(recs[0]["body"], "Fixes #38")
        self.assertEqual(recs[0]["author_date"], "2026-11-29T08:00:00+09:00")

    def test_direct_commits_skip_pr_merges_and_rebased_commits(self):
        prs = [pr(27, "feature/20-x", "MERGED", merged="2026-11-28T00:00:00Z",
                  merge_oid="bbbbbbbbbb"),
               pr(28, "feature/21-x", "MERGED", merged="2026-11-28T00:00:00Z",
                  commits=[("Rebased one", "2026-11-26T10:00:00Z")])]
        got = cu.direct_commits(cu.parse_log(self.LOG), prs, unpushed={"aaaaaaaaaa"})
        self.assertEqual(got, [{"sha": "aaaaaaa", "date": "2026-11-29T09:00:00+09:00",
                                "subject": "Direct fix", "refs": [38], "unpushed": True}])

    def test_attach_pr_commits(self):
        prs = [pr(27, "feature/20-x", "MERGED"), pr(28, "x", "MERGED")]
        node = {"number": 27, "commits": {"nodes": [
            {"commit": {"messageHeadline": "h", "authoredDate": "2026-11-26T00:00:00Z"}}]}}
        calls = []

        def runner(args):
            calls.append(args)
            if "view" in args:
                return json.dumps({"nameWithOwner": "o/r"})
            return json.dumps({"data": {"repository": {"pullRequests": {"nodes": [node]}}}})

        cu.attach_pr_commits(prs, None, runner)
        self.assertEqual(prs[0]["commits"],
                         [{"messageHeadline": "h", "authoredDate": "2026-11-26T00:00:00Z"}])
        self.assertEqual(prs[1]["commits"], [])
        self.assertIn("owner=o", calls[-1])
        self.assertIn("name=r", calls[-1])

    def test_attach_pr_commits_tolerates_failure(self):
        prs = [pr(27, "feature/20-x", "MERGED")]

        def runner(args):
            raise RuntimeError("no network")

        cu.attach_pr_commits(prs, "o/r", runner)
        self.assertEqual(prs[0]["commits"], [])

    def test_branches_merged_without_pr(self):
        merges = ("m1\x1f2026-11-29T00:00:00Z\x1f2026-11-29T00:00:00Z\x1f"
                  "Merge branch 'feature/42-y'\x1f\x1e\n"
                  "m2\x1f2026-11-28T00:00:00Z\x1f2026-11-28T00:00:00Z\x1f"
                  "Merge branch 'topic' into main\x1f\x1e\n"
                  "m3\x1f2026-11-27T00:00:00Z\x1f2026-11-27T00:00:00Z\x1f"
                  "Merge branch 'feature/20-x'\x1f\x1e\n"
                  "m4\x1f2026-11-26T00:00:00Z\x1f2026-11-26T00:00:00Z\x1f"
                  "Merge pull request #5 from o/x\x1f\x1e\n")
        prs = [pr(27, "feature/20-x", "MERGED", merged="2026-11-27T00:00:00Z", merge_oid="m3")]
        self.assertEqual(cu.merged_branch_names(cu.parse_log(merges), prs),
                         {"feature/42-y": "2026-11-29T00:00:00Z",
                          "topic": "2026-11-28T00:00:00Z"})


def turn(ts, prompt, branch="main", refs=(), session="s1"):
    return {"ts": ts, "branch": branch, "refs": list(refs), "ctx": 1, "output": 1,
            "input": 1, "prompt": prompt, "answer": "a", "session": session}


class IssuelessRowsTests(unittest.TestCase):
    def run_rows(self, turns, local=(), remote=(), merged=(), issues=(), prs=()):
        rows = cu.build_rows(list(issues), list(prs), list(local), list(remote), set(),
                             START, END, NOW, 7)
        assigned = cu.assign_turns(rows, turns)
        extra, extra_assigned = cu.issueless_rows(rows, turns, assigned, list(local),
                                                  list(remote), set(merged))
        return by_id(extra), extra_assigned

    def test_branch_without_issue(self):
        turns = [turn("2026-11-28T00:00:00Z", "build the dashboard", "worktree-dash"),
                 turn("2026-11-28T01:00:00Z", "more", "worktree-dash", refs=[20])]
        rows, got = self.run_rows(turns, local=["main", "worktree-dash"], issues=[issue(20)])
        r = rows["b:worktree-dash"]
        self.assertEqual((r["kind"], r["issue"], r["title"]),
                         ("branch", None, "worktree-dash"))
        self.assertEqual(r["status"], "noissue")
        self.assertEqual(r["links"], [link("branch", branch="worktree-dash",
                                           date="2026-11-28T00:00:00Z", unpushed=True)])
        self.assertIn("branch-local-only", r["flags"])
        self.assertEqual((r["start"], r["end"]),
                         ("2026-11-28T00:00:00Z", "2026-11-28T01:00:00Z"))
        self.assertEqual([t["prompt"] for t in got["b:worktree-dash"]],
                         ["build the dashboard", "more"])
        self.assertEqual(got["b:worktree-dash"][0]["basis"], ["branch"])

    def test_merged_or_deleted_branch_is_closed(self):
        turns = [turn("2026-11-28T00:00:00Z", "x", "topic-a"),
                 turn("2026-11-28T01:00:00Z", "y", "topic-gone")]
        rows, _ = self.run_rows(turns, local=["topic-a"], remote=["origin/topic-a"],
                                merged=["topic-a"])
        self.assertEqual(rows["b:topic-a"]["status"], "closed")
        self.assertNotIn("branch-local-only", rows["b:topic-a"]["flags"])
        self.assertEqual(rows["b:topic-gone"]["status"], "closed")
        self.assertIn("branch-gone", rows["b:topic-gone"]["flags"])

    def test_issue_and_pr_branches_get_no_branch_row(self):
        turns = [turn("2026-11-28T00:00:00Z", "x", "feature/20-x"),
                 turn("2026-11-28T01:00:00Z", "y", "chore/ci")]
        rows, _ = self.run_rows(turns, issues=[issue(20)], prs=[pr(51, "chore/ci")])
        self.assertEqual(rows, {})

    def test_unassigned_trunk_turns_split_into_segments(self):
        turns = [turn("2026-11-28T00:00:00Z", "first topic\nmore lines"),
                 turn("2026-11-28T00:10:00Z", "follow up"),
                 turn("2026-11-28T00:20:00Z", "fix #20", refs=[20]),
                 turn("2026-11-28T00:30:00Z", "another"),
                 turn("2026-11-28T00:05:00Z", "other session", session="s2abcdefghij")]
        rows, got = self.run_rows(turns, issues=[issue(20)])
        self.assertEqual(sorted(rows), ["t-s1-1", "t-s1-2", "t-s2abcdef-1"])
        r = rows["t-s1-1"]
        self.assertEqual((r["kind"], r["title"], r["status"]),
                         ("talk", "first topic", "noissue"))
        self.assertEqual((r["start"], r["end"]),
                         ("2026-11-28T00:00:00Z", "2026-11-28T00:10:00Z"))
        self.assertEqual(r["links"], [])
        self.assertEqual([t["prompt"] for t in got["t-s1-1"]],
                         ["first topic\nmore lines", "follow up"])
        self.assertEqual(got["t-s1-1"][0]["basis"], ["session"])
        self.assertEqual([t["prompt"] for t in got["t-s1-2"]], ["another"])

    def test_long_first_line_is_clipped(self):
        rows, _ = self.run_rows([turn("2026-11-28T00:00:00Z", "あ" * 100)])
        self.assertEqual(rows["t-s1-1"]["title"], "あ" * 59 + "…")


class AssignTurnsTests(unittest.TestCase):
    def test_branch_and_mention(self):
        rows = cu.build_rows([issue(22), issue(30)],
                             [pr(43, "feature/22-x")], [], [], set(), START, END, NOW, 7)
        turns = [
            {"ts": "2026-11-28T00:00:00Z", "branch": "feature/22-x", "refs": [], "ctx": 100,
             "output": 5, "input": 1000, "prompt": "p1", "answer": "a1", "session": "s1"},
            {"ts": "2026-11-28T01:00:00Z", "branch": "main", "refs": [43, 30], "ctx": 300,
             "output": 7, "input": 3000, "prompt": "p2", "answer": "a2", "session": "s1"},
            {"ts": "2026-11-28T02:00:00Z", "branch": "main", "refs": [], "ctx": 1,
             "output": 1, "input": 9, "prompt": "p3", "answer": "a3", "session": "s1"},
        ]
        got = cu.assign_turns(rows, turns)
        self.assertEqual([t["prompt"] for t in got["i22"]], ["p1", "p2"])
        self.assertEqual(got["i22"][0]["basis"], ["branch"])
        self.assertEqual(got["i22"][1]["basis"], ["mention"])
        self.assertEqual([t["prompt"] for t in got["i30"]], ["p2"])
        self.assertNotIn("refs", got["i22"][0])

        cu.attach_stats(rows, got)
        r = by_id(rows)["i22"]
        self.assertEqual(r["stats"], {"turns": 2, "max_ctx": 300, "input": 4000, "output": 12,
                                      "first": "2026-11-28T00:00:00Z",
                                      "last": "2026-11-28T01:00:00Z",
                                      "sessions": [{"id": "s1", "turns": 2, "max_ctx": 300,
                                                    "input": 4000, "output": 12,
                                                    "first": "2026-11-28T00:00:00Z",
                                                    "last": "2026-11-28T01:00:00Z"}]})
        self.assertEqual(by_id(rows)["i30"]["stats"]["turns"], 1)

    def test_row_without_turns_has_no_conversation_times(self):
        rows = cu.build_rows([issue(22)], [], [], [], set(), START, END, NOW, 7)
        cu.attach_stats(rows, {})
        stats = rows[0]["stats"]
        self.assertEqual((stats["turns"], stats["first"], stats["last"]), (0, None, None))
        self.assertEqual(stats["sessions"], [])

    def test_stats_split_turns_by_session_in_time_order(self):
        ts = [turn("2026-11-28T03:00:00Z", "c", session="s2"),
              turn("2026-11-28T01:00:00Z", "a", session="s1"),
              turn("2026-11-28T02:00:00Z", "b", session="s2"),
              turn("2026-11-28T04:00:00Z", "d", session="s1")]
        self.assertEqual(cu._stats(ts)["sessions"], [
            {"id": "s1", "turns": 2, "max_ctx": 1, "input": 2, "output": 2,
             "first": "2026-11-28T01:00:00Z", "last": "2026-11-28T04:00:00Z"},
            {"id": "s2", "turns": 2, "max_ctx": 1, "input": 2, "output": 2,
             "first": "2026-11-28T02:00:00Z", "last": "2026-11-28T03:00:00Z"}])

    def test_session_summaries_cover_every_turn(self):
        ts = [turn("2026-11-28T02:00:00Z", "later", session="s1"),
              turn("2026-11-28T01:00:00Z", "fix #6\nplease", session="s1"),
              turn("2026-11-29T01:00:00Z", "release", session="s2")]
        self.assertEqual(cu.session_summaries(ts), {
            "s1": {"title": "fix #6", "turns": 2, "first": "2026-11-28T01:00:00Z",
                   "last": "2026-11-28T02:00:00Z"},
            "s2": {"title": "release", "turns": 1, "first": "2026-11-29T01:00:00Z",
                   "last": "2026-11-29T01:00:00Z"}})

    def test_turns_on_unpushed_branch(self):
        rows = cu.build_rows([issue(20)],
                             [pr(27, "feature/20-x", "MERGED", merged="2026-11-27T00:00:00Z")],
                             ["feature/20-remaining"], [], set(), START, END, NOW, 7)
        turns = [{"ts": "2026-11-29T00:00:00Z", "branch": "feature/20-remaining", "refs": [],
                  "ctx": 1, "output": 1, "input": 1, "prompt": "p", "answer": "a",
                  "session": "s1"}]
        got = cu.assign_turns(rows, turns)
        self.assertEqual([t["basis"] for t in got["i20"]], [["branch"]])


# ----------------------------------------------------------------------
# Summary / annotate / render
# ----------------------------------------------------------------------

def sample_rows():
    rows = cu.build_rows(
        [issue(20), issue(22), issue(36), issue(40)],
        [pr(27, "feature/20-x", "MERGED", merged="2026-11-27T00:00:00Z"),
         pr(43, "feature/22-x")],
        ["feature/36-x"], [], set(), START, END, NOW, 7)
    turns = [turn("2026-11-28T00:00:00Z", "tidy the README"),
             turn("2026-11-28T00:10:00Z", "fix #20", refs=[20]),
             turn("2026-11-28T00:20:00Z", "README again")]
    assigned = cu.assign_turns(rows, turns)
    extra, extra_assigned = cu.issueless_rows(rows, turns, assigned, [], [], set())
    assigned.update(extra_assigned)
    rows += extra
    cu.attach_stats(rows, assigned)
    return rows, assigned


class SummaryTests(unittest.TestCase):
    META = {"start": START.isoformat(), "end": END.isoformat(), "days": 7}

    def test_counts_and_actions(self):
        rows, _ = sample_rows()
        r = by_id(rows)
        r["i22"]["action"] = "コンフリクトなし、マージ待ち"
        r["i36"]["action"] = "ブランチがローカルにだけある"
        r["t-s1-1"]["action"] = "コミットする"
        out = cu.summary_text(rows, self.META, url="https://example/a")
        lines = out.splitlines()
        self.assertEqual(lines[0], "直近 7 日（11/23–11/30）: Progress 3 件・Open 1 件・"
                                   "NoIssue 2 件・Close 0 件")
        self.assertIn("- #22 コンフリクトなし、マージ待ち", lines)
        self.assertIn("- #36 ブランチがローカルにだけある", lines)
        self.assertIn("- 「tidy the README」コミットする", lines)
        self.assertEqual(lines[-1], "https://example/a")

    def test_no_actions(self):
        rows, _ = sample_rows()
        self.assertIn("対応が必要なものはありません", cu.summary_text(rows, self.META))


class AnnotateTests(unittest.TestCase):
    def test_annotate_updates_action_and_note(self):
        rows, turns = sample_rows()
        unknown = cu.annotate(rows, {"i22": {"action": "merge", "note": "ok"},
                                     "i99": {"action": "x"}}, turns)
        self.assertEqual(by_id(rows)["i22"]["action"], "merge")
        self.assertEqual(by_id(rows)["i22"]["note"], "ok")
        self.assertEqual(unknown, ["i99"])

    def test_title_status_and_merge(self):
        rows, turns = sample_rows()
        unknown = cu.annotate(rows, {
            "t-s1-1": {"title": "README の整理", "status": "closed"},
            "t-s1-2": {"merge": "t-s1-1"},
        }, turns)
        self.assertEqual(unknown, [])
        r = by_id(rows)
        self.assertNotIn("t-s1-2", r)
        self.assertNotIn("t-s1-2", turns)
        self.assertEqual((r["t-s1-1"]["title"], r["t-s1-1"]["status"]),
                         ("README の整理", "closed"))
        self.assertEqual([t["prompt"] for t in turns["t-s1-1"]],
                         ["tidy the README", "README again"])
        self.assertEqual(r["t-s1-1"]["stats"]["turns"], 2)
        self.assertEqual(r["t-s1-1"]["end"], "2026-11-28T00:20:00Z")

    def test_merge_into_unknown_row_and_bad_status(self):
        rows, turns = sample_rows()
        unknown = cu.annotate(rows, {"t-s1-2": {"merge": "t-zz-9"}}, turns)
        self.assertEqual(unknown, ["t-zz-9"])
        self.assertIn("t-s1-2", by_id(rows))
        with self.assertRaises(ValueError):
            cu.annotate(rows, {"i22": {"status": "merged"}}, turns)


class RenderTests(unittest.TestCase):
    TEMPLATE = "<title>x</title><script>const DATA = /*__CATCHUP_DATA__*/null;</script>"

    def payload(self, html):
        s = html.split("const DATA = ", 1)[1].rsplit(";</script>", 1)[0]
        return json.loads(s.replace("<\\/", "</"))

    def test_injects_rows_and_turns_url(self):
        rows, _ = sample_rows()
        rows[0]["note"] = "</script><b>"
        html = cu.render_html(self.TEMPLATE, rows, {"project": "p"}, {"i20": []})
        self.assertNotIn("</script><b>", html)
        data = self.payload(html)
        self.assertEqual(data["rows"][0]["note"], "</script><b>")
        self.assertTrue(data["conversations"])
        self.assertEqual(data["turnsUrl"], "turns.json")
        self.assertIsNone(data["turns"])

    def test_inline_and_no_conversations(self):
        rows, _ = sample_rows()
        data = self.payload(cu.render_html(self.TEMPLATE, rows, {}, {"i20": [1]}, inline=True))
        self.assertEqual(data["turns"], {"i20": [1]})
        data = self.payload(cu.render_html(self.TEMPLATE, rows, {}, {"i20": [1]},
                                           no_conversations=True))
        self.assertFalse(data["conversations"])
        self.assertIsNone(data["turns"])
        self.assertIsNone(data["turnsUrl"])

    def test_no_conversations_drops_session_titles(self):
        rows, _ = sample_rows()
        meta = {"sessions": {"s1": {"title": "secret prompt", "turns": 1,
                                    "first": "a", "last": "b"}}}
        data = self.payload(cu.render_html(self.TEMPLATE, rows, meta, {},
                                           no_conversations=True))
        self.assertEqual(data["meta"]["sessions"], {"s1": {"turns": 1, "first": "a",
                                                           "last": "b"}})
        self.assertEqual(meta["sessions"]["s1"]["title"], "secret prompt")

    def test_title_names_the_project(self):
        tpl = f"<title>{cu.TITLE_PLACEHOLDER}</title>" + self.TEMPLATE
        meta = {"project": "a<b", "start": "2026-11-23T11:40:00+09:00",
                "end": "2026-11-30T11:40:00+09:00"}
        html = cu.render_html(tpl, [], meta, {})
        self.assertTrue(html.startswith("<title>a&lt;b 作業状況 11/23–11/30</title>"))
        html = cu.render_html(tpl, [], {}, {})
        self.assertTrue(html.startswith("<title>作業状況</title>"))

    def test_real_template_has_placeholders(self):
        tpl = cu.TEMPLATE_PATH.read_text(encoding="utf-8")
        self.assertIn(cu.PLACEHOLDER, tpl)
        self.assertIn(f"<title>{cu.TITLE_PLACEHOLDER}</title>", tpl)


# ----------------------------------------------------------------------
# collect end-to-end (fake runner, temp transcripts)
# ----------------------------------------------------------------------

class CollectTests(unittest.TestCase):
    def test_collect_writes_rows_and_turns(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            root = tmp / "proj"
            wt = tmp / "proj-wt"
            projects = tmp / "projects"
            main_dir = projects / encode_claude_project_path(root)
            wt_dir = projects / encode_claude_project_path(wt)
            other = projects / (encode_claude_project_path(root) + "-dashboard")
            for d in (main_dir, wt_dir, other):
                d.mkdir(parents=True)

            def write(d, sid, objs):
                (d / f"{sid}.jsonl").write_text(
                    "\n".join(json.dumps(o) for o in objs), encoding="utf-8")

            write(main_dir, "s1", [user("look at #20", "2026-11-28T00:00:00Z"),
                                   assistant([text("ok")], "2026-11-28T00:00:01Z", "a",
                                             usage(1, 2, 3, 4))])
            write(main_dir, "current", [user("about #20 now", "2026-11-29T00:00:00Z")])
            write(main_dir, "old", [user("#20 long ago", "2026-10-01T00:00:00Z")])
            write(wt_dir, "s2", [user("go", "2026-11-28T03:00:00Z", branch="feature/22-x")])
            write(other, "s3", [user("#20 elsewhere", "2026-11-28T00:00:00Z")])
            write(main_dir, "s4", [user("summary of #22 work", "2026-11-28T05:00:00Z",
                                        isCompactSummary=True)])
            write(main_dir, "s5", [user("tidy docs", "2026-11-28T06:00:00Z")])

            canned = {
                "--merged": "refs/heads/main\n",
                "--no-merges": "abc1234ffff\x1f2026-11-29T00:00:00Z\x1f2026-11-29T00:00:00Z"
                               "\x1fTweak\x1fFixes #20\n\x1e\n"
                               "def5678ffff\x1f2026-11-29T01:00:00Z\x1f2026-11-29T01:00:00Z"
                               "\x1fUnrelated\x1f\x1e\n",
                "--merges": "",
                "graphql": {"data": {"repository": {"pullRequests": {"nodes": []}}}},
                "@{u}..HEAD": "abc1234ffff\n",
                "--reverse": "2026-11-27T05:00:00Z\n2026-11-27T06:00:00Z\n",
                "issue": [issue(20), issue(22)],
                "pr": [pr(43, "feature/22-x")],
                "worktree": f"worktree {root.as_posix()}\nbranch refs/heads/main\n\n"
                            f"worktree {wt.as_posix()}\nbranch refs/heads/feature/22-x\n",
                "for-each-ref": "refs/heads/main\t2026-11-20T00:00:00Z\n"
                                "refs/heads/feature/22-x\t2026-11-27T07:00:00Z\n"
                                "refs/heads/feature/20-more\t2026-11-28T00:00:00Z\n"
                                "refs/remotes/origin/main\t2026-11-20T00:00:00Z\n",
            }
            calls = []

            def runner(args):
                calls.append(args)
                for key, val in canned.items():
                    if key in args:
                        return val if isinstance(val, str) else json.dumps(val)
                raise AssertionError(args)

            out = tmp / "out"
            cu.collect(root, out, START, END, NOW, runner=runner, projects_root=projects,
                       exclude_session="current", repo="o/r", days=7,
                       exclude_compact=True)

            data = json.loads((out / "rows.json").read_text(encoding="utf-8"))
            turns = json.loads((out / "turns.json").read_text(encoding="utf-8"))
            self.assertEqual(data["meta"]["project"], "proj")
            self.assertEqual(data["meta"]["repo"], "o/r")
            self.assertTrue(data["meta"]["exclude_compact"])
            rows = by_id(data["rows"])
            self.assertEqual(rows["i20"]["stats"]["turns"], 1)
            self.assertEqual([t["prompt"] for t in turns["i20"]], ["look at #20"])
            self.assertEqual([t["prompt"] for t in turns["i22"]], ["go"])
            self.assertEqual(turns["i22"][0]["basis"], ["branch"])
            self.assertEqual(
                [(x["kind"], x["branch"], x["sha"], x["date"], x["unpushed"])
                 for x in rows["i20"]["links"]],
                [("branch", "feature/20-more", None, "2026-11-27T05:00:00Z", True),
                 ("commit", None, "abc1234", "2026-11-29T00:00:00Z", True)])
            self.assertEqual(rows["t-s5-1"]["title"], "tidy docs")
            self.assertEqual(data["meta"]["sessions"]["s5"]["title"], "tidy docs")
            self.assertEqual(rows["t-s5-1"]["stats"]["turns"], 1)
            self.assertEqual([t["prompt"] for t in turns["t-s5-1"]], ["tidy docs"])
            gh_calls = [c for c in calls if c[0] == "gh"]
            for c in gh_calls:
                if "graphql" in c:
                    self.assertIn("owner=o", c)
                else:
                    self.assertTrue("--repo" in c and "o/r" in c, c)


if __name__ == "__main__":
    unittest.main()
