# Phase C の受け入れ確認（Windows、Witch）

## §9-19: レベル帯の遷移と共有コード

固定 PoB2 v0.23.1（`7d6f530cbdab20389ff8bc6ba97a37ac27f74e41`、ツリー `0_5`）を使用。比較用の合成ビルドは同じスロットでレベル・装備・スキル・通常ツリーを変更し、その都度 `poe2_pob_snapshot` で保存した。3つの ID を指定順に `poe2_pob_export_progression` に渡した。各コードは同一スロットに対する保存当時の単体 export と一致した。

| 保存段階 | メイン | 属性ノード `56216` | 前提装備 | Full DPS | EHP | Spirit 予約 / 総量 | デスクトップと一致した PlayerStat |
|---|---|---|---|---:|---:|---:|---:|
| Lv25 / Act 1 | Spark Lv3 | Intelligence | `act_white` / wand 25 | 14.01429 | 421.83523 | 30 / 30 | 102 / 102 |
| Lv45 / Act 3 | Fireball Lv6 | Strength | `act_white` / wand 45 | 33.08431 | 981.96523 | 30 / 60 | 104 / 104 |
| Lv65 / Act 5 | Spark Lv9 | Dexterity | `act_rare` / wand 65 | 101.83714 | 4003.49192 | 30 / 100 | 102 / 102 |

一括出力の差分 JSON では Lv25→45 で `2254, 9485, 60685`、Lv45→65 で `4739, 22419` が追加され、両遷移で `main_skill_changed=true` と `56216` の `attr_changed`（INT→STR→DEX）を確認した。

Windows デスクトップで各コードを新規の一時ビルドとして取り込み、PoB2 がローカルで Generate / Copy したコードを比較した。全割当ノード、属性別ノード集合（属性 XML の記載順は除外）、メインとスキルグループ、および全保存 PlayerStat が一致。Arctic Armour Lv1 は全段階で有効。ゲームやユーザーの既存ビルドには操作せず、共有サイトにも送信していない。

最終の全回帰は `uv run --locked --python 3.12 --extra overlay pytest -q` で **94 件成功、スキップなし**。既存の実エンジン回帰用に、作業ツリー外の合成ビルドを `POE2_ADVISOR_TEST_BUILD` に指定した。

## §9-20: 装備前提と最適化の結果

同じ Witch Lv65 / Act 3・空通常ツリー・Spark Lv9 / Arctic Armour Lv9 で、wand / レベル帯65の装備前提だけを切り替えた。`objective="act_run"`, `method="greedy"`, `max_evaluations=20`, `max_seconds=40`。スコアへの装備の影響を比較するため、この検証では耐性・属性・Life/ES のチェックを明示的に無効にした。

| ジョブが返した `gear_template` | 実評価数 | 最良通常点 | 主要ノードの取得順 |
|---|---:|---:|---|
| `act_white` | 20 | 8 | Raw Power → Practiced Signs |
| `act_rare` | 20 | 11 | Raw Power → Practiced Signs → Pure Energy → Dampening Shield |

初手の近傍候補の順位は同じだったが、Raw Power の1点あたり利得は `0.042857143` → `0.022307692`、20回評価後の最良ツリーと取得順は変わった。全体最適を示す結果ではない。

さらに Mercenary Lv45 / Act 3、Galvanic Shards Lv5、crossbow / レベル帯45で、装備前提だけを変えて `eval_neighbors(objective="act_run", max_hops=9, limit=24)` を比較した。同じ候補のうち Ricochet（41210）は1位→2位、Projectile Damage（59915）は4位→1位となり、相対順位の逆転を確認した。
