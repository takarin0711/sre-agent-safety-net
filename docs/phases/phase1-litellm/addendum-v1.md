# Phase 1 追補 V1: 全滅時に fail-fast するか

本編の [design.md](design.md) / [result.md](result.md) の判定は書き換えない。これは追補である。

## 設計（測定前に記述: 2026-12-22）

### 何を確かめるか

N-01 の 2 回目は 31.2 秒後に 500 を返し、「全デプロイ cooldown 中は `timeout` 設定値ぶん待たされる」と解釈した。
しかし次の 2 つの交絡が残っていた。

- エージェントの OpenAI SDK は `max_retries` 未指定（既定 2）で、**クライアント側でも再試行していた**。
  N-01 の POST 6 件 / 4 件は「SDK の試行回数 × 2 デプロイ」と一致する
- `timeout` と `cooldown_time` がともに 30 秒で、どちらに由来する待ちか区別できない

**仮説**: LiteLLM は全デプロイ cooldown 中のリクエストを即座に拒否しており、
待っていたのは `Retry-After` に従った SDK である。

### 条件

`litellm/config.v1.yaml`（全滅構成 / `timeout: 15` / `cooldown_time: 45` / `num_retries: 0` / `allowed_fails: 2`）。
各シナリオの前に `--force-recreate` で cooldown を消す。

| ID | 呼び出し側 | FAULT_MODE | 流し方 |
| --- | --- | --- | --- |
| V1-A | curl（再試行なし） | server_error | 間を空けず 6 回 |
| V1-B | エージェント（SDK 既定 = 再試行 2） | server_error | 間を空けず 2 回 |
| V1-C | エージェント（`max_retries=0`） | server_error | 間を空けず 6 回 |
| V1-D | curl（再試行なし） | timeout（無応答） | 間を空けず 4 回 |
| V1-E | エージェント（SDK 既定 = 再試行 2） | timeout（無応答） | 1 回 |

### 判定基準

1. **注入の成立**: injector に POST が届いている。0 件のリクエストは、前後のリクエストで経路の生存を示せること
2. **fail-fast する**と言えるのは、V1-A で injector に POST が 1 件も届かないリクエストが存在し、
   かつその所要時間が 1 秒未満のとき。`timeout`（15 秒）前後かかれば**しない**
3. **待っていたのは SDK** と言えるのは、V1-B の 2 回目が `cooldown_time`（45 秒）前後かかり、
   V1-C にはその待ちが無いとき。15 秒前後なら仮説は棄却
4. ステータスコード・`Retry-After`・エラー本文は、合否ではなく**記録項目**とする

## 結果

実施: 2026-12-22。LiteLLM のイメージは `sha256:bd089afdcd35…`（ローカルに残っていた 2 か月前の `main-stable`）。
V1-C〜E は cooldown が混ざらないよう、専用のネットワークとコンテナに分けて並行実行した。
**V1-E だけは修正前のコード（HEAD = `e971f0e`）**で実行した。

| ID | 結果 | injector への POST |
| --- | --- | --- |
| V1-A | 1〜3 回目: 500（0.67 / 0.10 / 0.10 秒）。**4〜6 回目: 429 を 0.05 秒で返す** | 6 件（1〜3 回目のみ。4 回目以降は 0 件） |
| V1-B | 1 回目 2.20 秒、**2 回目 46.25 秒**（どちらも 500） | 10 件（6 + 4） |
| V1-C | 1〜3 回目: 500（0.70 / 0.11 / 0.11 秒）。**4〜6 回目: 429 を 0.06 秒で受け取る** | 6 件 |
| V1-D | 4 回とも 408、**30.1〜30.7 秒**。cooldown に入らない | 8 件（毎回 2 件） |
| V1-E | 408、**92.4 秒** | 6 件（3 試行 × 2 デプロイ） |

全デプロイ cooldown 中の応答（V1-A 4 回目以降）:

```
HTTP/1.1 429 Too Many Requests
retry-after: 45
{"error": {"message": "No deployments available for selected model, Try again in 45 seconds. ...",
           "type": "all_deployments_in_cooldown", "code": "429"}}
```

エビデンス: `assets/v1-{a,b,c,d,e}-client.log` / `assets/v1-{a,b,c,d,e}-injector.log`

## 判定

| # | 基準 | 判定 |
| --- | --- | --- |
| 1 | 注入の成立 | 成立（全シナリオで POST を確認） |
| 2 | fail-fast するか | **する。** POST 0 件・0.05 秒 |
| 3 | 待っていたのは SDK か | **SDK だった。** 2 回目は `cooldown_time`（45 秒）に連動し、`max_retries=0` では消えた |

## 考察

1. **N-01 の解釈は誤りだった。** 31.2 秒は `timeout` ではなく、SDK が `Retry-After` に従って待った時間である。
   N-01 の合否（例外が握り潰されない）は変わらない。Phase 5 で未解明だった
   「`num_retries: 0` なのに POST 6 件」も、SDK の 3 試行 × 2 デプロイで説明がつく
2. **速いのは「エラーを返す障害」だけである。** 無応答型では、1 リクエストが
   デプロイ数 × `timeout` かかる。V1-D の間隔では cooldown にも入らず、4 回とも同じだけ待った。
   本番設定（`timeout: 60`、2 デプロイ）に当てはめると**通知まで約 120 秒**、
   修正前なら約 360 秒の計算になる（どちらも外挿であり未実測）
3. **`allowed_fails: 2` は、短い間隔では設定どおり 3 回の失敗で発動した。** 公式ドキュメントの設定例は
   「`cooldown_time` 内に N 回を超えて失敗したら」と時間窓つきで説明しており、
   F-05（15 秒間隔）と V1-D で発動しなかったことと矛盾しない。窓の長さは測っていない
4. **全滅の通知に載る例外の型が 2 種類になる。** cooldown 前は `InternalServerError`、
   cooldown 中は `RateLimitError`。後者をプロバイダのレート制限と読み違えないこと

## 対応

`agents/main.py` の OpenAI クライアントを `max_retries=0` にした（[D-032](../../decisions.md)）。
`tests/test_llm_client.py` で固定している。
