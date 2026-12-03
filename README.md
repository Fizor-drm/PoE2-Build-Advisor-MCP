# poe2-advisor

PoB2 のビルドを読み込み、公式トレードの出品を1部位ずつ差し替えて評価する stdio MCP サーバー。Python 3.12 以上を使う。

## 起動

このディレクトリで次を実行する。Windows x64 のセットアップは公式ポータブル版の ZIP（約383 MB）と対応する HeadlessWrapper を取得し、SHA-256 を確認してユーザーのキャッシュに展開する。初回の load・stats・audit にはセットアップを省略できる。

```powershell
uv sync --locked --python 3.12
uv run --locked poe2-advisor setup pob2
uv run --locked poe2-advisor
```

Muse の stdio サーバー設定例。最初の引数に続くパスをプロジェクトの実際の場所に合わせる。

```json
{
  "mcpServers": {
    "poe2-advisor": {
      "command": "uv",
      "args": ["--directory", "D:/Project/Development/PoE2 Build Advisor MCP", "run", "--locked", "poe2-advisor"]
    }
  }
}
```

各 MCP プロセスが名前付きスロットをメモリに持つ。次のセッションで再利用するビルドは export で保存する。LuaJIT は初回の再計算で起動し、サーバー終了時に停止する。Windows では公式配布物の LuaJIT DLL を子プロセスで実行する。他 OS では対応コミットの `src` ディレクトリ、LuaJIT 2.1、lua-utf8 などの依存を利用者が用意し、`POE2_ADVISOR_POB2` と必要に応じて `POE2_ADVISOR_LUAJIT` を指定する。実機検証環境は Windows x64。

## ツール

| ツール | 入力と用途 |
|---|---|
| `poe2_pob_load` | `code` に共有コード、PoB2 XML、または `https://pobb.in/<id>` を渡す。既定スロットは `main`。 |
| `poe2_pob_stats` | 選択中のビルドの保存値と Config を返す。移動速度とクリティカル倍率の単位は %。元素 Max Hit が個別の場合は `max_hit_by_element` を参照。 |
| `poe2_pob_audit` | 耐性、属性要求、Spirit、レベル別の生存目安、武器セットの不一致を検査する。目安値の出所は `target_source` に含む。 |
| `poe2_pob_eval_item` | `slot`、`equip_slot`、`item_text` を指定して再計算する。評価後は元の XML から復元する。 |
| `poe2_pob_apply_item` | 評価と同じ入力で差し替えを確定する。以後の stats・audit・export は適用後の状態を参照する。 |
| `poe2_pob_export` | `format` に `code` または `xml` を指定する。 |
| `poe2_trade_search` | 部位、必須 mod 条件、Exalted 建て上限を指定する。既定10件、最大20件。レート制限時は `truncated`、`reason`、`retry_after` を確認する。 |
| `poe2_price_check` | ユニーク名またはアイテムテキストを指定する。分位点は実際に取得した価格順の出品サンプルが対象。ユニークの7日傾向は poe2scout の日次履歴。ベース種別による照合時は対象範囲を warnings で知らせる。 |
| `poe2_find_upgrades` | 部位、予算、目的、任意の `required_filters`・`keep_mods` で最大20候補を評価する。`by_score` と `by_gain` に順位を返す。 |

### ビルド作成・編集（v0.2.2 Phase A）

以下のツールは固定版 PoB2 ランタイムで動く。新規ビルドは `poe2_pob_create` で名前付きスロットに作り、単体書き出しは既存の `poe2_pob_export`、レベル帯ごとの一括書き出しは Phase C の `poe2_pob_snapshot` / `poe2_pob_export_progression` を使う。

| ツール | 主な指定 |
|---|---|
| `poe2_pob_create` | `class`（例: `Witch`）、`slot`、`level`、任意の `ascendancy`・`act`・`bonus_points`・`bonus_spirit`。既定の装備は `act_white`。 |
| `poe2_pob_set_level` | `slot`、`level` と任意の `act`・`bonus_points`。割り当て済みツリーが予算を超える場合は変更を拒否する。 |
| `poe2_pob_set_gear_template` | `gear_template` は `act_white` / `act_rare` / `none`。`weapon_type` と `level_band`（10 / 25 / 45 / 65）は任意。初案の装備と mod は [テンプレート JSON](src/poe2_advisor/builder/gear_templates.json) で調整できる。 |
| `poe2_pob_set_config` | `config` の指定項目だけ更新する。例: `{"enemy_level":65,"enemy_type":"boss","shocked":true}`。レベル明示で固定し、`enemy_level: null` で解除する。PoB2 の上限に達した場合は指定値と実効値を返す。 |
| `poe2_pob_set_skills` | `skill_groups` を丸ごと差し替える。各グループは `label` と `gems`（`name`・`level`・`quality`・`enabled`）を持つ。`main_skill_group` はグループのラベル。 |
| `poe2_pob_set_tree` | `nodes` と `mode`（`replace` / `add` / `remove`）。`add` は最短経路を補完し、`remove` による孤立は既定で拒否する。属性選択には `node_overrides`（例: `{"56216":"str"}`）。 |
| `poe2_tree_lookup` | `query` にノード名の一部または ID を指定。固定データの版と出所、効果、隣接、属性選択可否を返す。 |

[Windows デスクトップ版での照合結果](docs/phase-a-windows-verification-ja.md)

### ツリー評価・最適化（v0.2.2 Phase B）

既存スロットを変更せずに、固定版 PoB2 の通常パッシブ経路を実測比較・非同期探索する。`tree_info`・`eval_neighbors`・最適化ジョブは同一の決定的 multi-source BFS frontier（既定 `max_hops=4`、候補 0 件時は最寄り notable/keystone まで半径拡張し `radius_expanded: true`、ジュエルソケット・アセンション・武器セット専用ノードは候補除外）を共有する。

| ツール | 主な指定と挙動 |
|---|---|
| `poe2_pob_tree_info` | `slot`、任意の `max_hops`（既定 4）・`exclude_nodes`。割当済みノード、分離予算、取得キーストーン、frontier を返す。 |
| `poe2_pob_eval_neighbors` | `slot`、`objective`（`balanced` 既定 / `dps` / `ehp` / `act_run`）、`limit`（既定 20）、`max_hops`（既定 4）。経路全体を PoB2 で実評価して 1 ポイント当たり利得で順位付けし、元のスロットは変更しない。属性自動配分の予備計算も含めて実再計算は最大 40 回で打ち切る。 |
| `poe2_pob_optimize_start` | `slot`、`objective`、`constraints`、`method`（`greedy` 既定 / `beam`）、`beam_width`（既定 5）、`max_evaluations`（既定 **1500**）、`max_seconds`（既定 **600**）、任意の `seed_tree`・`gear_template`・`config`。開始時にスロットをディープコピーして即時 `job_id` を返す。同時実行は 1 件のみ（2 件目は `job_already_running`）。 |
| `poe2_pob_optimize_status` | `job_id`。`state`（`running` / `paused` / `done` / `cancelled` / `failed`）、`evaluated_count`、`cache_hits`、経過時間、現時点の最良 stats を返す。 |
| `poe2_pob_optimize_result` | `job_id`。完了・取消後に `best_tree`、`stats`、`evaluated_count`、`optimality: "best_of_evaluated"`、探索中の副産物 `pareto[]`（最大 3、`pareto_note: "byproduct_of_search"`）を返す。ハード制約を満たす候補がない場合は `constraints_unsatisfiable` と最小不足候補・不足内訳を返す。反映は `poe2_pob_set_tree` で明示的に行う。 |
| `poe2_pob_optimize_cancel` | `job_id`。次の評価境界で停止し、それまでの最良候補を `optimize_result` で取得可能にする。 |

- **評価方式と上限**：Phase B では検証済みの Phase A フルリロード再計算（`evaluation_mode: "full_reload"`）を再利用する。in-place ツリー操作は未採用のため、仕様 §8-2 / §11-2 に従い既定予算を **1500 実評価 / 600 秒** としている（Bridge の自動再試行を含む実エンジン呼出回数を計上し、候補キャッシュは XML を保持しない軽量レコードで管理する）。
- **優先制御と再現性**：実評価 1 回ごとにエンジンロックを解放して通常ツールを優先し、待機中はジョブを `paused` に遷移させる。キャッシュ・ビーム重複排除キーは「通常ノード集合＋確定済み `node_overrides`」で、属性割り当て違いを別ツリーとして扱う。探索途中はソフトペナルティと優先修復で進め、最終形のみハード制約（レベル帯前提の元素耐性・属性要求・Life/ES 目安・`require_nodes`）を適用する。

[Windows デスクトップ版との近傍評価の照合](docs/phase-b-windows-verification-ja.md)

### 遷移表（v0.2.2 Phase C）

名前付きスロットの現在確定状態（XML・`node_overrides`・スキル・Config・装備テンプレート・`patch`/`league`・`source`）をスロットとは別のメモリストア（最大 32 件、上限超過時は上書きせず構造化拒否）へ不変キャプチャし、指定順の PoB 共有コード列と型付き差分 JSON を出力する。Markdown 表への整形は呼び出し側で行う。

| ツール | 主な指定と挙動 |
|---|---|
| `poe2_pob_snapshot` | `slot` と `label`（1〜120 文字）。元のスロットや実行中の最適化ジョブを変更・混在させず、固定版ツリー/クラスガードを通してスナップショットを保存し、`snapshot_id` と状態要約を返す。 |
| `poe2_pob_export_progression` | `snapshots[]`（1〜32 件の順序付き `snapshot_id` 列）。再計算やジョブ実行を行わず、`poe2_pob_export` と共通のコード変換による PoB 共有コード列と、ノード追加/削除/武器セット間移動、属性割り当てと `auto` 来歴、スキルグループ/ジェム順序・重複・メイン切替、Config の `Input` / `Placeholder`、測定 stats と不明値（`null`）の差分を JSON で返す。 |

- **出所と不変性**：保存値（`pob_saved_stats`）と再計算値（`pob_recalculated`）、XML 読込で来歴不明の `auto` / `gear_customized`（`null`）、およびキャプチャ時点の `patch` / `league` をそのまま保持し、混在時はトップレベルを `mixed` と警告で明示する。サーバーの `lifespan` 終了時にスナップショットストアを解放する。

[Windows デスクトップでの3レベル帯の照合と装備別の比較](docs/phase-c-windows-verification-ja.md)

例えば load 後に、次の引数で Boots の候補を比較できる。現在装備に指定 mod がなければ理由を返す。

```json
{
  "slot": "main",
  "equip_slot": "Boots",
  "budget_exalted": 100,
  "objective": "balanced",
  "required_filters": [{"text": "#% increased Movement Speed", "min": 25}],
  "keep_mods": ["movement_speed"],
  "socket_mode": "as_listed"
}
```

装備評価・適用・厳選で `socket_mode` に `transfer_current` を指定すると、候補の既存ソケットに現在装備の Rune / Soul Core を移した場合の数値を返す。Jewel には `jewel_socket` で割り当て済みのノード ID を渡す。武器セット I / II は別の部位として扱う。単一スロット制限に該当する武器変更はエラーになる。

## 設定と数値の読み方

`POE2_ADVISOR_CONFIG` に TOML ファイルのパスを指定して同名の設定を上書きできる。レベル帯の `bands` を指定した場合は配列全体を置き換える。連絡先は `POE2_ADVISOR_CONTACT` からも指定できる。HTTP は既定で環境変数のプロキシ設定を使わない。プロキシ経由でしか外に出られない環境では `POE2_ADVISOR_TRUST_ENV=1` を指定すると `HTTP_PROXY` などの環境設定を使うようになる（有効時は httpx が解釈できない IPv6 項目を `NO_PROXY` から取り除く）。

```toml
patch = "0.5.5"
league = "Forbidden Rites"
contact = "poe2mcp@muse.ai"
online_only = true
indexed = "1week"
calc_timeout = 30
dps_loss_limit = 0.10
ehp_loss_limit = 0.15
```

- `patch` と `league` は設定した分析対象を表す。保存値は `pob_saved_stats`、適用後と候補評価は `pob_recalculated`。保存 XML にない値や非有限値は `null` と警告になる。Full DPS が0のまま保存されたビルドでは、絶対デルタ順に切り替える。
- 検索のオンライン・鮮度条件は search に送信する。取得後に同一セラー・同一装備を重複排除し、有効な価格が10件以上なら p10 未満を除く。除外件数は取得後に観測できた件数。価格上限は公式サイトの Exalted 相当で検索し、取得後にも採用レートで検査する。
- 歴史的な出品価格の分布と区別するため、`price_check` は取得件数・集計件数・検索ヒット総数を別々に返す。poe2scout と poe.ninja の通貨レートは観測時刻付き。各出品の `rate_source` で採用元を確認できる。
- キャッシュとレート制限状態は `~/.cache/poe2-advisor/market.sqlite3` に保存する。trade2 は60秒、相場・レートは10分。通信は未認証で行い、fetch 結果は公開表示用フィールドとアイテムテキストだけを保存する。
- Config の既定値と保存済み入力は `boss_source` で区別する。複合スキルで選択されたサブスキルを XML から特定できない場合は警告が付く。audit のキーストーン判定はツリー 0_1〜0_5 の割当と装備テキストから確定できるものを対象とする。

## 検証

```powershell
uv run --locked pytest -q
uv run --locked python scripts/trade2_spike.py
```

後者は実際の trade2 に検索1回と最大10件の fetch 1回を送る。2026-12-01 に Forbidden Rites で両方 HTTP 200 を確認。観測した IP 制限は search が 5/10秒、15/60秒、30/300秒、600/21600秒、fetch が 12/4秒、16/12秒、50/300秒、1000/21600秒。本体は応答ヘッダーから都度判定する。鑑定済み出品5件を PoB2 で実際に読み込み、Rune 付き・固有スキル付き装備を含めて評価できた。

Windows の公式デスクトップ版 v0.23.1 で提供されたレベル93 Blood Mage を照合した。保存値は EHP 29,722、物理・元素・カオス Max Hit は 12,413 / 43,776 / 37,751。Rune 付き Boots の変更を独立に再現すると、適用後の export とデスクトップで再保存した105項目の PlayerStat が一致した。20連続評価、プロセス強制終了後の再試行、異なる武器形式の拒否も実行した。同じビルドで公式 Helmet 出品の推奨1位を照合し、Life +222・EHP +4,246 が一致した。これらは検証時点の観測値。

## 依存とデータの出所

- MCP Python SDK / FastMCP と Pydantic は MIT、HTTPX は BSD-3-Clause。Python 依存は `uv.lock` に記録する。
- 計算は MIT ライセンスの Path of Building Community (PoE2) v0.23.1、コミット `7d6f530cbdab20389ff8bc6ba97a37ac27f74e41` を使用。セットアップは配布物のライセンスを含めて展開する。データは Grinding Gear Games に帰属し、stat ID は固定した PoB2 同梱の公式 trade2 データ表をローカルで読む。[上流のライセンス](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/blob/7d6f530cbdab20389ff8bc6ba97a37ac27f74e41/LICENSE.md)
- 出品は公式 trade2、ユニークの日次履歴・通貨レートは poe2scout、補助レートは poe.ninja の PoE2 economy を参照する。実ビルドの共有コード・XML はリポジトリに含めない。[poe2scout API](https://api.poe2scout.com/openapi/v1.json)
