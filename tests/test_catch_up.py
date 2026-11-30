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
       closed=None, updated=None, closes=(), title=None, mergeable="MERGEABLE"):
    return {"number": n, "title": title or f"pr {n}", "state": state,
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


class BuildRowsTests(unittest.TestCase):
    def build(self, issues, prs, local=(), remote=(), active=(), stale_days=7):
        return by_id(cu.build_rows(issues, prs, list(local), list(remote), set(active),
                                   START, END, NOW, stale_days))

    def test_merged_pr_with_issue_still_open(self):
        rows = self.build([issue(20)],
                          [pr(27, "feature/20-x", "MERGED", merged="2026-11-27T00:00:00Z")])
        r = rows["i20"]
        self.assertEqual(r["status"], "merged")
        self.assertEqual(r["pr"]["number"], 27)
        self.assertEqual(r["branch"], "feature/20-x")
        self.assertIn("merged-but-issue-open", r["flags"])
        self.assertEqual(r["start"], "2026-11-26T00:00:00Z")
        self.assertEqual(r["end"], "2026-11-27T00:00:00Z")
        self.assertEqual((r["action"], r["note"]), ("", ""))

    def test_open_pr_and_conflict(self):
        rows = self.build([issue(22)], [pr(43, "feature/22-x", mergeable="CONFLICTING")])
        self.assertEqual(rows["i22"]["status"], "open")
        self.assertIn("pr-open", rows["i22"]["flags"])
        self.assertIn("conflict", rows["i22"]["flags"])

    def test_issue_without_pr_and_local_only_branch(self):
        rows = self.build([issue(36), issue(37)], [],
                          local=["feature/36-x", "feature/37-y", "main"],
                          remote=["origin/feature/37-y", "origin/main"])
        self.assertEqual(rows["i36"]["status"], "no-pr")
        self.assertIn("no-pr", rows["i36"]["flags"])
        self.assertIn("branch-local-only", rows["i36"]["flags"])
        self.assertEqual(rows["i36"]["branch"], "feature/36-x")
        self.assertNotIn("branch-local-only", rows["i37"]["flags"])
        self.assertEqual(rows["i37"]["branch"], "feature/37-y")
        self.assertEqual(rows["i36"]["start"], "2026-11-25T00:00:00Z")
        self.assertIsNone(rows["i36"]["end"])

    def test_unpushed_branch_beside_merged_pr(self):
        rows = self.build([issue(20)],
                          [pr(27, "feature/20-x", "MERGED", merged="2026-11-27T00:00:00Z")],
                          local=["feature/20-x", "feature/20-remaining", "main"],
                          remote=["origin/main"])
        r = rows["i20"]
        self.assertEqual(r["status"], "merged")
        self.assertIn("branch-local-only", r["flags"])
        self.assertEqual(r["branch"], "feature/20-x")
        # The merged PR's head (deleted on the remote) is not unpushed work.
        self.assertEqual(r["local_branches"], ["feature/20-remaining"])

    def test_merged_pr_head_left_locally_is_not_flagged(self):
        rows = self.build([issue(20)],
                          [pr(27, "feature/20-x", "MERGED", merged="2026-11-27T00:00:00Z")],
                          local=["feature/20-x"], remote=["origin/main"])
        self.assertNotIn("branch-local-only", rows["i20"]["flags"])
        self.assertEqual(rows["i20"]["local_branches"], [])

    def test_unpushed_branch_beside_open_pr(self):
        rows = self.build([issue(22)], [pr(43, "feature/22-x")],
                          local=["feature/22-x", "fix/22-followup"],
                          remote=["origin/feature/22-x"])
        self.assertIn("branch-local-only", rows["i22"]["flags"])
        self.assertEqual(rows["i22"]["local_branches"], ["fix/22-followup"])

    def test_closed_issue_does_not_flag_local_branch(self):
        rows = self.build([issue(34, "CLOSED", updated="2026-11-29T00:00:00Z",
                                 closed="2026-11-29T00:00:00Z")],
                          [pr(35, "feature/34-x", "MERGED", merged="2026-11-29T00:00:00Z")],
                          local=["feature/34-more"])
        self.assertNotIn("branch-local-only", rows["i34"]["flags"])
        self.assertEqual(rows["i34"]["local_branches"], [])

    def test_long_open(self):
        rows = self.build([issue(18, created="2026-11-18T00:00:00Z")], [])
        self.assertIn("long-open", rows["i18"]["flags"])
        self.assertEqual(rows["i18"]["age_days"], 12)
        rows = self.build([issue(19, created="2026-11-28T00:00:00Z")], [])
        self.assertNotIn("long-open", rows["i19"]["flags"])

    def test_closed_issue_without_pr(self):
        rows = self.build([issue(34, "CLOSED", updated="2026-11-29T00:00:00Z",
                                 closed="2026-11-29T00:00:00Z", reason="NOT_PLANNED")], [])
        self.assertEqual(rows["i34"]["status"], "closed")
        self.assertEqual(rows["i34"]["flags"], [])

    def test_unlinked_pr_gets_own_row(self):
        rows = self.build([], [pr(50, "chore/deps", "MERGED", merged="2026-11-29T00:00:00Z")])
        self.assertIsNone(rows["p50"]["issue"])
        self.assertEqual(rows["p50"]["status"], "merged")

    def test_primary_pr_prefers_open_then_latest(self):
        rows = self.build([issue(9)], [
            pr(60, "feature/9-a", "CLOSED", closed="2026-11-26T00:00:00Z"),
            pr(61, "feature/9-b", "OPEN", created="2026-11-27T00:00:00Z"),
        ])
        self.assertEqual(rows["i9"]["pr"]["number"], 61)
        self.assertEqual(rows["i9"]["other_prs"], [60])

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
        self.assertEqual(r["stats"], {"turns": 2, "max_ctx": 300, "input": 4000, "output": 12})
        self.assertEqual(by_id(rows)["i30"]["stats"]["turns"], 1)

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
        [issue(20), issue(22), issue(36)],
        [pr(27, "feature/20-x", "MERGED", merged="2026-11-27T00:00:00Z"),
         pr(43, "feature/22-x")],
        ["feature/36-x"], [], set(), START, END, NOW, 7)
    return rows


class SummaryTests(unittest.TestCase):
    def test_counts_and_actions(self):
        rows = sample_rows()
        r = by_id(rows)
        r["i22"]["action"] = "コンフリクトなし、マージ待ち"
        r["i20"]["action"] = "#27 はマージ済みだが #20 が Open → 閉じ忘れ？"
        r["i36"]["action"] = "ブランチがローカルにだけある"
        meta = {"start": START.isoformat(), "end": END.isoformat(), "days": 7}
        out = cu.summary_text(rows, meta, url="https://example/a")
        lines = out.splitlines()
        self.assertEqual(lines[0], "直近 7 日（11/23–11/30）: マージ 1 件・Open の PR 1 件・"
                                   "PR のない issue 1 件")
        self.assertIn("- #43（#22）コンフリクトなし、マージ待ち", lines)
        self.assertIn("- #27（#20）#27 はマージ済みだが #20 が Open → 閉じ忘れ？", lines)
        self.assertIn("- #36 ブランチがローカルにだけある", lines)
        self.assertEqual(lines[-1], "https://example/a")

    def test_no_actions(self):
        meta = {"start": START.isoformat(), "end": END.isoformat(), "days": 7}
        out = cu.summary_text(sample_rows(), meta)
        self.assertIn("対応が必要なものはありません", out)


class AnnotateTests(unittest.TestCase):
    def test_annotate_updates_action_and_note(self):
        rows = sample_rows()
        unknown = cu.annotate(rows, {"i22": {"action": "merge", "note": "ok"},
                                     "i99": {"action": "x"}})
        self.assertEqual(by_id(rows)["i22"]["action"], "merge")
        self.assertEqual(by_id(rows)["i22"]["note"], "ok")
        self.assertEqual(unknown, ["i99"])


class RenderTests(unittest.TestCase):
    TEMPLATE = "<title>x</title><script>const DATA = /*__CATCHUP_DATA__*/null;</script>"

    def payload(self, html):
        s = html.split("const DATA = ", 1)[1].rsplit(";</script>", 1)[0]
        return json.loads(s.replace("<\\/", "</"))

    def test_injects_rows_and_turns_url(self):
        rows = sample_rows()
        rows[0]["note"] = "</script><b>"
        html = cu.render_html(self.TEMPLATE, rows, {"project": "p"}, {"i20": []})
        self.assertNotIn("</script><b>", html)
        data = self.payload(html)
        self.assertEqual(data["rows"][0]["note"], "</script><b>")
        self.assertTrue(data["conversations"])
        self.assertEqual(data["turnsUrl"], "turns.json")
        self.assertIsNone(data["turns"])

    def test_inline_and_no_conversations(self):
        rows = sample_rows()
        data = self.payload(cu.render_html(self.TEMPLATE, rows, {}, {"i20": [1]}, inline=True))
        self.assertEqual(data["turns"], {"i20": [1]})
        data = self.payload(cu.render_html(self.TEMPLATE, rows, {}, {"i20": [1]},
                                           no_conversations=True))
        self.assertFalse(data["conversations"])
        self.assertIsNone(data["turns"])
        self.assertIsNone(data["turnsUrl"])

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

            canned = {
                "issue": [issue(20), issue(22)],
                "pr": [pr(43, "feature/22-x")],
                "worktree": f"worktree {root.as_posix()}\nbranch refs/heads/main\n\n"
                            f"worktree {wt.as_posix()}\nbranch refs/heads/feature/22-x\n",
                "for-each-ref": "refs/heads/main\nrefs/heads/feature/22-x\n"
                                "refs/remotes/origin/main\n",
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
            gh_calls = [c for c in calls if c[0] == "gh"]
            self.assertTrue(all("--repo" in c and "o/r" in c for c in gh_calls))


if __name__ == "__main__":
    unittest.main()
