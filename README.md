# cc-workflow

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Claude Code](https://img.shields.io/badge/Claude%20Code-Plugin-D97757)](https://claude.com/code)

Claude Code の作業を支援する設定プラグイン。同梱 `CLAUDE.md` のセッション注入、自動レビュー・自動開発ループ、直近セッションの日報、issue 単位の作業キャッチアップ、コンテキスト窓とレート制限を表示するステータスラインを提供する。

## 動作要件

- [Claude Code](https://claude.com/code) CLI
- Python 3.9 以上（標準ライブラリのみ）
- bash + [`jq`](https://jqlang.org/)
- Windows で使う場合は Git for Windows（bash 提供）と Python 3 の両方が必要

## 使い方

### このセッションだけで試す

```sh
git clone https://github.com/jtfrom9/cc-workflow.git <plugin-root>
claude --plugin-dir <plugin-root>
```

### 永続インストール

`.claude-plugin/marketplace.json` を用意した上で、このリポジトリをローカル marketplace として登録する。

```sh
claude plugin marketplace add <plugin-root>
claude plugin install cc-workflow
```

## 機能

### CLAUDE.md の注入

`SessionStart` フックでプラグイン同梱の [`CLAUDE.md`](CLAUDE.md) を `additionalContext` として注入する。質問への回答順、指摘への対応、コメント言語、ブランチ確認、TDD などの作業ルールが毎セッション適用される。

### 自動レビュー・修正ループ（`auto-review-loop` スキル）

ユーザが **実装指示文中にキーワード「自動レビューで」/「auto review」を明示** したときだけ
起動するモデル起動スキル。通常の「実装して」では起動しない。TDD で実装し、選択された
レビュアー×観点でレビューし、Claude のトリアージを挟んで有限回だけ修正ループを回す。

- 起動時に **2問**（誰にレビューさせるか／どの観点で見るか、ともに複数選択可）を問いかける。
  既定は単一の Claude サブエージェント。Codex を選んだ場合は導入・ログインを確認し、
  未導入なら黙ってスキップせず別レビュアーを選ばせる。
- レビュアーは共通インターフェース（入力＝変更＋観点、出力＝指摘リスト）の背後にあり、
  ループ制御を変えずに追加できる（[`skills/auto-review-loop/reviewers.md`](skills/auto-review-loop/reviewers.md)）。
- 全レビュー結果が出揃ってから Claude が **自動でトリアージ**（修正可否はユーザに問わない）。
  偽陽性は理由付きで退け、妥当な must-fix のみ TDD で修正する。
- 「修正 → 再レビュー」の往復は **最大2回**。再レビューは前ラウンドで指摘を出した
  レビュアー×観点のみに絞る。3回目相当でなお must-fix が残れば打ち切り、未解決を要約して
  ユーザへ差し戻す。
- run 状態は `~/.cc-workflow/reviews/<project>/<run-id>/`（`state.json` ＋ ラウンド毎の
  レビュー全文）に保存し、リポジトリは汚さない。詳細は
  [ストレージレイアウト](docs/storage-layout.md) を参照。

Codex をレビュアーに使う場合は Codex CLI のインストールとログインが必要。

### 自走開発ループ（`auto-dev-loop` スキル）

ユーザの指示文に **「自走で」/「auto dev」を明示** したとき、または
`/cc-workflow:auto-dev-loop` を明示起動したときだけ起動する。GitHub issue から
「いま対応できるもの」を選び、worktree 上で並行実装し、`auto-review-loop` でレビューしてから
PR を作る。その後も issue/PR コメントを監視し、指示（追加・修正・取りやめ・マージ）に従い続ける。

- GitHub への副作用（issue・ブランチ・PR・条件付きマージ）を伴うため、起動時に必ず方針を確認する。
- 状態はローカルに持たず、`auto-dev-loop` ラベルの **トラッキング issue の description**
  （人間向けの進捗テーブル ＋ HTML コメント内の機械可読 JSON）に置く。別マシン・別セッションからも再開できる。
- 依存ゲート・並行枠・テーブルと状態の変換といった決定的な計算は `tools/auto_dev_loop.py` が担い、
  判断と `gh` 操作は Claude が行う。
- 明確な停止指示が来るまで PR/issue の確認を続ける。詳細手順は
  [`skills/auto-dev-loop/references/playbook.md`](skills/auto-dev-loop/references/playbook.md) を参照。

### 日報（`daily-report` スキル）

「今日のセッションを要約して」「日報」「daily report」などで起動する。現在のプロジェクトの
**直近 24 時間** の Claude Code セッションを、**最大 3 項目・合計 400 字以内** の日報に要約する。

- transcript（`~/.claude/projects/`）からの発話抽出は `tools/daily_report.py` が行い、
  何を残すかは Claude が判断する。
- 全プロジェクト横断（`--all-projects`）、窓の長さ（`--hours N`）、特定日（`--date YYYY-MM-DD`）を指定できる。
- transcript を読むだけで、`~/.cc-workflow/` には何も書き込まない。

### キャッチアップ（`catch-up` スキル）

「何やってたっけ」「キャッチアップして」「放置してるのある？」、または `/cc-workflow:catch-up` で
起動する。Claude Code のセッション（transcript）と GitHub の issue/PR を突き合わせ、
**issue 単位の一覧ページ**（Artifact / HTML）と **ターミナルの短い要約** を出す。

- 既定は起動ディレクトリのプロジェクト＋その worktree・直近 7 日。「3日分」「会話なしで」などの
  自然文を `--days 3` / `--no-conversations` に読み替える。
- 状況は NoIssue（issue の無い作業）／Open（issue だけで未着手）／Progress（PR・ブランチ・
  main への直接のコミットのどれかがある）／Close の 4 つ。PR の有無やマージの有無では区別しない。
- issue の無い作業も、ブランチ単位、またはセッション内で連続する会話の区間単位で行にする。
  Claude が会話を読んで題名を付け、同じ話題の区間をまとめ、終わったかを判断する。
- 収集・描画は `tools/catch_up.py`（`collect` → `annotate` → `render` → `summary`）が担い、
  「対応が必要なこと」は Claude が自動の印（マージ済みだが issue が Open、
  push されていないブランチ、長期間 Open 等）と会話から判断して書く。
- ページは状況での絞り込み、セッション別のまとめ、最初・最後の会話の時刻での並び替え、列幅の変更、会話（往復ごとのコンテキスト・出力
  トークン付き）の展開に対応し、表示設定はブラウザに保存される。
- 会話の本文は transcript の内容がそのまま載るので、共有する前に中身を確認すること。
- 結果は `~/.cc-workflow/reports/<project>/<run-id>/` に保存する。同じプロジェクトで前回の
  Artifact があれば、上書きするか別の Artifact にするかを確認する。

`gh` CLI のインストールと認証が必要。

### ステータスライン

`tools/status_line.py` を `~/.claude/settings.json` の `statusLine` に設定すると、
コンテキスト窓の使用量・推定コスト・**レート制限ウィンドウの残量** を1行で表示する。

```
📁 cc-workflow · 🧠 ██████░░░░ 562k/1M (56%) · claude-opus-5-5 · 💰$1.23 · 🟢 85% 2h21m · 7d 96%
└ フォルダ ┘   └─ コンテキスト窓使用量 ──────────────────┘   └ 推定コスト ┘ └ 5時間窓の残量＋リセット ┘ └ 7日 ┘
```

```json
{
  "statusLine": {
    "type": "command",
    "command": "python3 /<plugin-root>/tools/status_line.py"
  }
}
```

表示内容はすべて Claude Code が stdin に渡す JSON（[公式 docs](https://code.claude.com/docs/en/statusline)）
から描画し、transcript の解析やネットワークアクセスは行わない。

- 🧠: `context_window`（`used_percentage` / `context_window_size`）。初回応答前と `/compact` 直後は `—`
- 💰: `cost.total_cost_usd`。Claude Code がクライアント側で定価から見積もった値で、実請求額ではない
- 🟢/🟡/🟠/🔴: `rate_limits.five_hour` / `seven_day` の残量。Pro/Max サブスクリプションのみ表示

## 保存されるデータ

このプラグインは `~/.cc-workflow/` にランタイム状態を保存する。`auto-review-loop` の run 状態（`reviews/`）、`catch-up` の収集結果とページ（`reports/`）、セッション毎の sentinel（`state/`）が対象。詳細は [ストレージレイアウト](docs/storage-layout.md) を参照。

## ドキュメント

- [ストレージレイアウト](docs/storage-layout.md) — `~/.cc-workflow/` 配下のディレクトリ構造、project の決定方法、状態のクリーンアップ

## License

[MIT](LICENSE)
