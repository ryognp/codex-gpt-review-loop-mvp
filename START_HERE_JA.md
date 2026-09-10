# Codex × GPT Review Loop MVP v0.3.0 — かんたんスタートガイド

このツールは、**AIに実装を依頼 → テスト/チェック → 別のAIまたは人がレビュー → 必要なら修正**という開発ループを、run単位で安全に管理するためのMVPです。

v0.3.0で最も分かりやすい使い方は、**Codexを実装担当、ChatGPT/GPTをレビュー担当**にして、manual handoffでつなぐ方法です。

## まず覚える流れ

```text
あなたがタスクを決める
  ↓
Review Loopでrun開始
  ↓
implementer用 request.md をCodexへ渡す
  ↓
Codexが実装
  ↓
Review Loopが設定済みcheckと変更差分を確認
  ↓
reviewer用 request.md をChatGPT/GPTへ渡す
  ↓
APPROVE → 完了
REQUEST_CHANGES → 修正して再レビュー（最大2 iteration）
```

## 1. プロジェクト設定を用意する

`config/projects.example.json` を参考に、対象プロジェクト用のJSONを作ります。

重要なのは次の3点です。

- `project_root`: 開発対象プロジェクトの絶対パス
- `runs_dir`: run記録の保存先。**project treeの外側**を指定
- `max_iterations`: `1` または `2`

最初の運用では `implementer` と `reviewer` をどちらも `manual` にすると分かりやすく安全です。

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

表示された `request.md` をCodexまたはChatGPT/GPTへ渡します。

AIの回答は、`request.md` に記載された**exact response envelope**に従ってUTF-8の `response.json` にします。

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
- [Project config example](config/projects.example.json)
- [README](README.md)

---

**最初の一歩:** 対象プロジェクト用configを作り、1件の小さなbounded taskを `start` してください。
