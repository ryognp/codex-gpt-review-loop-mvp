# オペレータークイックスタート

この文書は、実装済みの `review_loop.cli` を使って run を開始・確認・再開し、human gate と manual handoff を扱うための最短手順です。以下の例は project root で実行し、run の保存先には project tree の外側にある実在のディレクトリを指定してください。パッケージのインストールは不要です。

## 1. run を開始する

ローカルプロジェクト用の構成ファイルを指定して `start` を実行します。構成ファイル内の絶対 `runs_dir` が保存先です。

```sh
PYTHONPATH=src python3 -B -m review_loop.cli start \
  --project-config /absolute/path/to/project-config.json \
  --run-id local-demo \
  --task "境界を定めた変更を実装し、レビューする"
```

構成の `max_iterations` は 1 または 2 で、実装上の上限は `max_iterations=2` です。3回目の iteration には進みません。

## 2. run を確認する

1件の現在状態は `status` で確認します。

```sh
PYTHONPATH=src python3 -B -m review_loop.cli status \
  --runs-dir /absolute/path/to/review-loop-runs \
  --run-id local-demo
```

保存済み run の一覧は `list` で確認します。

```sh
PYTHONPATH=src python3 -B -m review_loop.cli list \
  --runs-dir /absolute/path/to/review-loop-runs
```

run の `final-summary.md` は `summary` で表示します。

```sh
PYTHONPATH=src python3 -B -m review_loop.cli summary \
  --runs-dir /absolute/path/to/review-loop-runs \
  --run-id local-demo
```

## 3. run を再開する

中断された run は同じ run ID のまま `resume` します。

```sh
PYTHONPATH=src python3 -B -m review_loop.cli resume \
  --runs-dir /absolute/path/to/review-loop-runs \
  --run-id local-demo
```

通常の human gate を明示的に承認して再開する場合だけ、`--approve` と `--approved-by` を使います。

```sh
PYTHONPATH=src python3 -B -m review_loop.cli resume \
  --runs-dir /absolute/path/to/review-loop-runs \
  --run-id human-demo \
  --approve \
  --approved-by operator
```

完了済みの implementer、check、change capture、reviewer の各 step は、`resume` 時に再実行されません。manual/capability handoff は `resume --approve` の対象ではなく、次章の `handoff-import` で処理します。

## 4. manual handoff を処理する

external model を利用できない場合は manual handoff を使います。run が `WAITING_FOR_HUMAN` になったら、まず `handoff-export` で run-owned の `request.json` と `request.md` の場所を確認します。

```sh
PYTHONPATH=src python3 -B -m review_loop.cli handoff-export \
  --runs-dir /absolute/path/to/review-loop-runs \
  --run-id local-demo
```

`request.md` に示された response envelope を正確に使い、UTF-8 の `response.json` を作成します。`run_id`、`gate_id`、`role`、`iteration`、`schema_version` を request と一致させてください。implementer の `result` は `summary` と、重複のない project-relative path 配列である `changed_files` のちょうど2 fieldです。reviewer の `result` は request に示された reviewer schema に従います。指定外の field は追加しません。

作成した応答を `handoff-import` で取り込みます。

```sh
PYTHONPATH=src python3 -B -m review_loop.cli handoff-import \
  --runs-dir /absolute/path/to/review-loop-runs \
  --run-id local-demo \
  --response /absolute/path/to/response.json
```

import は identity と schema を検証し、応答を1回だけ消費して同じ run を再開します。再度の import や replay は拒否されます。

## 5. exact approval gate を処理する

`approvals` は、run に保存された exact approval gate と、その承認に必要な値を表示します。

```sh
PYTHONPATH=src python3 -B -m review_loop.cli approvals \
  --runs-dir /absolute/path/to/review-loop-smoke-runs \
  --run-id m3-smoke
```

承認する場合は、表示された gate ID、action digest、role、iteration、capability の完全な組を `approve` に渡します。次の例の digest は、必ず `approvals` が実際に表示した値に置き換えてください。

```sh
PYTHONPATH=src python3 -B -m review_loop.cli approve \
  --runs-dir /absolute/path/to/review-loop-smoke-runs \
  --run-id m3-smoke \
  --gate-id external-smoke-reviewer-001 \
  --digest DISPLAYED_ACTION_DIGEST \
  --role reviewer \
  --iteration 1 \
  --capability local_process \
  --capability external_model \
  --capability network \
  --acknowledge
```

承認後の継続には、`--approve` を付けずに `resume` を使います。

```sh
PYTHONPATH=src python3 -B -m review_loop.cli resume \
  --runs-dir /absolute/path/to/review-loop-smoke-runs \
  --run-id m3-smoke
```

拒否する場合は、`approve` の代わりに `deny` を使います。

```sh
PYTHONPATH=src python3 -B -m review_loop.cli deny \
  --runs-dir /absolute/path/to/review-loop-smoke-runs \
  --run-id m3-smoke \
  --gate-id external-smoke-reviewer-001 \
  --reason "operator policy により拒否"
```

approval の resolution と consumption は single-use です。承認済み、拒否済み、期限切れ、不一致、または消費済みの approval は再利用できません。manual/capability handoff の処理には `approve` ではなく `handoff-import` を使います。

## 6. 状態と exit code

`start`、`resume`、`status`、`summary` の exit code mapping は次のとおりです。

| 状態 | exit code |
| --- | ---: |
| `APPROVED` | 0 |
| `FAILED` | 1 |
| active または interrupted | 2 |
| `WAITING_FOR_HUMAN` | 3 |
| `BLOCKED` | 4 |

`list` の成功は 0、run が missing または unreadable の場合は 1 です。

## 7. 安全上の注意

credential、API key、token、password、secret は、manual response や log に書かないでください。run の操作では request に示された境界を守り、表示された identity、digest、capability を推測で補わないでください。external model を利用できない場合は manual handoff に切り替え、完了済み step を再実行せずに同じ run を継続してください。
