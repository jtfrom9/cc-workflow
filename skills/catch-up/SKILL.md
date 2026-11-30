---
name: catch-up
description: >-
  GitHub の issue/PR を単位に、作業の状況・進捗・放置を一覧にする。Claude Code のセッション
  （transcript）と GitHub の状態を突き合わせ、issue 単位の一覧ページ（HTML / Artifact）と
  ターミナルの短い要約を出す。ユーザが「何やってたっけ」「キャッチアップして」
  「放置してるのある？」「catch-up」等、離れていた作業の状況把握を求めたとき、または
  `/cc-workflow:catch-up` で起動する。直近の 1 日の要約だけを求める「日報」は daily-report を使う。
allowed-tools: Bash, Read, Write, Artifact, AskUserQuestion
---

# catch-up

作業から離れて戻ってきたときに、**何をしていたか／どこまで進んだか／放置がないか** を
issue 単位でまとめる。事実の収集と描画は決定的ヘルパ `tools/catch_up.py` に任せ、
**「対応が必要なこと」の判断だけ自分で行う**。

ヘルパは `${CLAUDE_PLUGIN_ROOT}/tools/catch_up.py` にある。以下の `catch_up.py` は
実際にはこの絶対パスで呼ぶこと（`python3 "${CLAUDE_PLUGIN_ROOT}/tools/catch_up.py" …`）。

## 引数の読み替え

範囲などは自然文でも受け付け、ヘルパの引数に読み替える。

| ユーザの言い方 | 引数 |
|---|---|
| 「3日分」「この3日」 | `collect --days 3` |
| 「この1週間」（既定） | `collect --days 7` |
| 「11/20 から」「11/20〜11/25」 | `collect --since 2026-11-20 [--until 2026-11-25]` |
| 「会話なしで」 | `render --no-conversations` |
| 「compact の要約を除いて」 | `collect --exclude-compact-summaries` |
| 別リポジトリを指定 | `collect --repo owner/name` |

## 手順

### 1. 集める（事実のみ）

```sh
python3 catch_up.py collect [--days N | --since YYYY-MM-DD [--until …]] [--repo owner/name]
                            [--exclude-compact-summaries]
```

- 標準出力に出力ディレクトリ `DIR`（`~/.cc-workflow/reports/<project>/<run-id>/`）が出る。
- `DIR/rows.json`: `{meta, rows}`。行の種類（`kind`）と id は次のとおり。
  - `issue`（`i<N>`）: issue 1 件。紐づく PR とブランチをすべて持つ
  - `pr`（`p<N>`）: issue に紐づかない PR
  - `branch`（`b:<ブランチ名>`）: issue・PR のどれにも当たらないブランチでの作業
  - `talk`（`t-<session>-<k>`）: issue のない会話。どの行にも当たらない往復を、セッションの中で
    連続する区間ごとにまとめたもの。`title` は区間の最初のプロンプトの 1 行目
- 各行に `status`・`title`・時刻・`links`・自動の印 `flags`・空の `action` / `note`・
  会話の集計 `stats`（往復数・最大コンテキスト・入力・出力・最初と最後の往復の時刻 `first` / `last`、
  同じ集計のセッション別の内訳 `sessions`）が入る。`meta.sessions` はセッション id → 最初のプロンプトの
  1 行目 `title` と往復数・最初と最後の時刻（`render --no-conversations` では `title` を落とす）。
- `links` はその行の作業を時系列に並べたもの。各要素の `kind` は次のどれか。`merged` はマージ済み、
  `unpushed` は push されていないもの。
  - `pr`: PR（`pr`・`state`・head の `branch`。日時は PR の作成日時）
  - `branch`: PR の無いブランチ。日時は main に無い最初のコミットの日時。PR を作らずに main に
    マージして消したブランチも、マージコミット（`Merge branch '…'`）から拾う
  - `commit`: PR を作らずに main に直接入れたコミット（`sha`・`subject`）。main の本流
    （first-parent）のマージ以外のコミットのうち、メッセージ（本文を含む）に issue 番号があり、
    PR のマージ・squash でできたものでも、最近マージされた 100 件の PR から rebase で入ったもの
    でもないもの
- `DIR/turns.json`: 行 id → その行に関係する往復（プロンプト・回答・ctx・出力・拾った基準）。
- 実行中のこのセッションは自動で除外される（`--exclude-session <sid>` で明示も可）。
- 既定では `/compact` 後の要約も 1 つの往復として扱う。要約は compact 前の話題の番号を多く含み、
  期間外の issue の行にも「番号に言及」で載ることがある。`--exclude-compact-summaries` を付けると
  要約を往復として扱わず、その後の回答は compact 前の最後のプロンプトの往復にまとまる。
- `gh` の認証が無い・リポジトリでない等で失敗したら、エラーをそのまま伝えて終了する。

`status` の意味（PR の有無やマージの有無では区別しない）:

| status | 表示 | 意味 |
|---|---|---|
| `noissue` | NoIssue | issue が無い作業で、まだ終わっていない（Open の PR、取り込まれていないブランチ、issue のない会話） |
| `open` | Open | issue はあるが何も進んでいない（`links` が空。PR・番号付きのブランチ・番号に触れた main への直接のコミットのどれも無い） |
| `progress` | Progress | issue が Open で、上のどれかがある |
| `closed` | Close | issue がクローズ済み。issue が無い場合は、PR がクローズ・マージされた、ブランチが main に取り込まれた・消えた |

`flags` の意味:

| flag | 意味 |
|---|---|
| `merged-but-issue-open` | マージ済みの PR があり Open の PR は無いが、issue が Open のまま（閉じ忘れか、続きの作業がある） |
| `pr-open` | Open の PR がある |
| `conflict` | Open の PR がコンフリクトしている |
| `branch-local-only` | PR の head でなく、リモートにも無いブランチがある（push されていない作業） |
| `branch-gone` | `branch` 行のブランチがローカルにもリモートにも無い（削除済み） |
| `long-open` | 作成から `--stale-days`（既定 7）日以上 Open のまま（`age_days` に日数） |

### 2. 「対応が必要なこと」を書く・issue のない作業を整理する（判断）

`rows.json` を読み、必要に応じて `turns.json` の該当行の会話も読んで、各行に
`action`（対応が必要なこと）と `note`（補足）を付ける。

- `action` は **ユーザが次に手を動かすべきこと** だけ。無ければ空のままにする（空の行は
  「対応が必要」に数えない）。例: 「コンフリクトなし、マージ待ち」「#27 はマージ済みだが
  #20 が Open → 閉じ忘れ？」「ブランチがローカルにだけある（push されていない）」
  「12 日前から Open のまま」
- `note` は状況の補足。例: 「重複でクローズ（#34 に統合）」「前提の #38 は完了。着手できる」
- `flags` は手掛かりで、そのまま action にしなくてよい。会話から事情が分かれば
  （意図的に保留、別 PR で対応済み 等）それを優先する。

`talk` 行（と必要なら `branch` 行）は機械的に区切っただけなので、会話を読んで整える。

- `title`: 話題が分かる短い名前を付ける（例: 「README の更新」「0.16.5 のリリース」）。
- `merge`: 同じ話題の区間（別の話題を挟んで再開したもの、別セッションの続き）を 1 行にまとめる。
  値はまとめ先の行 id。往復はまとめ先に移り、元の行は消える。issue の行にまとめてもよい
  （その issue の話をしていたのに番号に触れなかった往復）。
- `status`: 作業が終わったもの（コミット・リリース済み、質問に答えて完結した等）は `closed`。
  続いているものは `noissue` のまま。
- 「リリースして」「/plugin」のような操作だけの往復は、関係する話題の行にまとめるか、
  独立した行のまま `closed` にする。

書いた内容は JSON（`{"<row id>": {"action": "…", "note": "…", "title": "…", "status": "…",
"merge": "<row id>"}}`、どのキーも省略可）にしてスクラッチパッドに保存し、次で反映する。
存在しない行 id（まとめ先を含む）があると終了コード 1、未知の `status` はエラーで知らせる。

```sh
python3 catch_up.py annotate DIR --file <notes.json>
```

### 3. 描く・公開する

```sh
python3 catch_up.py render DIR [--no-conversations]
```

`DIR/index.html` ができる（会話は `turns.json` を fetch して表示する）。

**会話の本文には transcript の内容がそのまま載る。** 公開前に `turns.json` を流し読みし、
秘密情報（トークン・パスワード・顧客データ等）が含まれていないか確認する。気になるものが
あればユーザに伝え、`--no-conversations` を提案する。Artifact は非公開で作られるが、
共有する前にも確認するようユーザに伝える。

**Artifact ツールがある場合:**

1. Artifact ツールは作業ディレクトリかスクラッチパッドの中のファイルしか送れないので、
   `index.html` と `turns.json` をスクラッチパッドの `catch-up/` にコピーする。
2. 前回の URL を確認する: `python3 catch_up.py artifact-url`。何も出なければ新規に公開する。
3. 前回の URL があれば、`action: "read"` でその Artifact を読む。
   - 読めない（削除済み・リンク切れ）なら、確認せずに新規に公開する。
   - 読めたら、**上書きするか、別の Artifact にするかを AskUserQuestion でユーザに確認する**。
     質問には前回の Artifact のタイトル（プロジェクト名と期間が入っている）と URL を載せ、
     今回の期間と見比べられるようにする。選択肢は「上書きする」と「別の Artifact にする」。
   - ユーザが起動時の指示ですでに選んでいる（「上書きで」「新しく作って」等）なら、確認せずにそれに従う。
4. 公開する。`file_path` はコピーした `index.html`、`files` は
   `{"turns.json": "<コピーした turns.json>"}`（`--no-conversations` のときは不要）。
   上書きなら前回の URL を `url` に渡す。新規・別の Artifact なら `url` を渡さず、`icon` は `list`。
5. 返ってきた URL を保存する: `python3 catch_up.py artifact-url --set <URL>`。
   別の Artifact にした場合も、新しい URL で置き換える（次回の確認はこの新しい方が対象になる）。

**Artifact ツールが無い場合:** `render DIR --inline` で会話を埋め込んだ HTML を作り、
`DIR/index.html` のパスを伝える。

### 4. ターミナルの要約

```sh
python3 catch_up.py summary DIR [--url <Artifact の URL>]
```

出力をそのまま返す（件数の 1 行・対応が必要なもの・リンク）。前置きは付けない。

## ページの機能（`template.html`）

- 列: 会話（ボタンで展開）／最初の会話・最後の会話（JST。見出しのクリックでその列で並び替え、もう一度で昇順・降順。会話の無い行は常に末尾）／issue（issue の無い行は「issue なし」と
  `title`）／PR・ブランチ（`links` を時系列に 1 行ずつ。`ブランチ #PR`、PR の無いブランチは
  ブランチ名だけ、main への直接のコミットは hash。マージ済みは取り消し線、push されていないものは
  赤字で `(unpushed)`。クローズした PR は薄く表示）／状況（`flags` は表示しない）／
  対応が必要なこと（要対応の行は左端に印）／往復・最大コンテキスト・入力合計・出力合計（チェックで表示）
- 状況での絞り込み（すべて／対応が必要／Progress／Open／NoIssue／Close）
- 「セッション別にまとめる」で、表をセッションごとの見出し（期間・往復数・最初のプロンプト）で区切る。
  複数のセッションにまたがる行はそれぞれの下に出て、時刻・往復数・トークンと会話はそのセッションの分だけになる。
  会話の無い行は末尾の「会話の無い行」にまとめる
- 列幅はドラッグで変更、ダブルクリックで初期幅に戻す
- 絞り込み・並び順・列幅・表示設定は localStorage に保存
- 会話を開くと先頭にアウトライン（各往復の時刻とプロンプトの 1 行目、クリックで移動）を出し、
  右下に前後の往復へ移動するボタンを常に表示する
- 表の行ごとに非表示の印を付けられる。ツールバーの「非表示にした行も表示」がオンのときは、
  印の付いた行も薄く表示され、先頭の「非表示」列のチェックで印を付け外しできる。オフのときは
  印の付いた行とチェック列が消える。印は行 id（`i<issue>` / `p<PR>`）で localStorage に
  保存するので、同じ Artifact なら次の実行の後も残る
- 会話の各往復に、その時点のコンテキスト・その往復の入力と出力・拾った基準（ブランチ一致／番号に言及）を表示
- 入力は往復内の API 呼び出しごとの input + cache_read + cache_creation の合計（同じ message id は 1 回）。
  ツール呼び出しのたびにコンテキスト全体が入力として数えられるので、実際の消費量に近い
