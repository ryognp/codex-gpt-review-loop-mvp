# Review Loop CLI スタートガイド

小さなコード変更を対象に、実装の引き継ぎ、必須チェック、レビュー、必要な再修正を1件のrunに記録します。手動方式では、人がそれぞれの依頼を実装担当とレビュー担当に渡します。

## まずデモを試す

リポジトリのルートで実行します。架空のプロジェクトを一時ディレクトリに作り、両方の手動引き継ぎと、変更したファイルの必須チェックを再現します。アカウント、APIキー、外部モデルは不要です。

```sh
python3 -B examples/manual_demo.py
```

```text
WAITING_FOR_HUMAN (implementer)
WAITING_FOR_HUMAN (reviewer)
APPROVED (1 iteration)
```

[デモのソース](examples/manual_demo.py)には、実行できる設定と応答JSONの例があります。自分のプロジェクトで使う場合は、以下の手順で引き継ぎます。

## まず覚える流れ

```text
あなたがタスクを決める
  ↓
Review Loopでrun開始
  ↓
implementer用 request.md を実装担当へ渡す
  ↓
実装担当が変更する
  ↓
Review Loopが必須チェックを実行し、設定があれば差分を記録
  ↓
reviewer用 request.md をレビュー担当へ渡す
  ↓
APPROVE → 完了
CHANGES_REQUIRED → 修正して再レビュー（最大2 iteration）
```

## 1. プロジェクト設定を用意する

手動方式の設定は[デモのソース](examples/manual_demo.py)を参考に、対象プロジェクト用のJSONを作ります。`implementer` と `reviewer` の両方に `"adapter": "manual"` を指定します。

重要なのは次の3点です。

- `project_root`: 開発対象プロジェクトの絶対パス
- `runs_dir`: run記録の保存先。**project treeの外側**を指定
- `max_iterations`: `1` または `2`

`checks` には、対象プロジェクトで実行できる実際のローカルコマンドを指定します。差分採取用コマンドを用意していない場合は `change_capture` を `null` にします。

## 2. runを開始する

Review Loopのproject rootから実行します。

```sh
PYTHONPATH=src python3 -B -m review_loop.cli start \
  --project-config /absolute/path/to/project-config.json \
  --run-id my-task-001 \
  --task "変更範囲を限定して機能を修正し、レビューする"
```

manual adapterの場合、runは `WAITING_FOR_HUMAN` で停止し、AIへ渡すrequestを生成します。

## 3. requestをAIへ渡す

```sh
PYTHONPATH=src python3 -B -m review_loop.cli handoff-export \
  --runs-dir /absolute/path/to/review-loop-runs \
  --run-id my-task-001
```

表示された `request.md` を、その役割の担当者へ渡します。たとえば実装をCodexに、レビューを別の担当者やツールに引き継げます。

回答は、`request.md` の応答形式に従ってUTF-8の `response.json` にします。レビューの `verdict` は[上の流れ](#まず覚える流れ)にある判定名を使います。

## 4. responseを戻して続行する

```sh
PYTHONPATH=src python3 -B -m review_loop.cli handoff-import \
  --runs-dir /absolute/path/to/review-loop-runs \
  --run-id my-task-001 \
  --response /absolute/path/to/response.json
```

import時に `run_id`、`gate_id`、role、iteration、schemaが検証されます。同じresponseの再利用/replayは拒否されます。

実装後は、設定したrequired checksが通った場合だけreviewerへ進みます。

## 5. 状態を確認する

現在状態:

```sh
PYTHONPATH=src python3 -B -m review_loop.cli status \
  --runs-dir /absolute/path/to/review-loop-runs \
  --run-id my-task-001
```

最終まとめ:

```sh
PYTHONPATH=src python3 -B -m review_loop.cli summary \
  --runs-dir /absolute/path/to/review-loop-runs \
  --run-id my-task-001
```

主な状態は次のとおりです。

| 状態 | 意味 |
| --- | --- |
| `APPROVED` | レビュー承認。run完了 |
| `WAITING_FOR_HUMAN` | 人間がrequestをAIへ渡す/responseを戻す必要あり |
| `BLOCKED` | 安全条件や承認条件などで停止 |
| `FAILED` | check、adapter、schema等の失敗 |

## おすすめの使い方

最初は、**既存ファイル1〜3個程度に変更範囲を限定した小さなタスク**で試してください。

例:

```text
対象: Prompt Maker
目的: 入力フォームの1つの不具合を修正
変更許可: 関連する既存ファイルだけ
実装: Codex
checks: 既存のtypecheck/lint/test/buildのうち安全なlocal check
レビュー: ChatGPT/GPT
最大修正回数: 1回（max_iterations=2）
```

大規模な「アプリ全体を完成させる」のようなタスクより、境界を明確にした小さな変更の方がv0.3.0に向いています。

## 安全ルール

- API key、token、password、secretをrequest/response/logへ書かない
- manual/capability handoffを `resume --approve` で代用しない
- external model / network / credential accessは承認条件を推測しない
- completed stepを手動で再実行しない
- `runs_dir` は対象projectの外に置く
- production、Git write、package install等はproject policyで明示的に制御する

## 詳細ドキュメント

より詳しいCLI操作、manual handoff、exact approval gate、exit codeについては以下を参照してください。

- [日本語オペレータークイックスタート](docs/OPERATOR_QUICKSTART_JA.md)
- [手動方式のデモと設定例](examples/manual_demo.py)
- [ローカルコマンド方式の設定例](config/projects.example.json)
- [README](README.md)

---

**最初の一歩:** 対象プロジェクト用configを作り、1件の小さなbounded taskを `start` してください。
