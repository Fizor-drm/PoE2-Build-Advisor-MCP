# ビルド作成・編集 Phase A: Windows 実機照合

- PoB2 デスクトップ v0.23.1、ヘッドレスは固定コミット `7d6f530cbdab20389ff8bc6ba97a37ac27f74e41`、ツリー `0_5`。
- Witch Lv65、Act 3、`act_white` / wand、通常敵 Lv65。比較用の合成ビルドであり、ゲーム内装備条件を満たすビルド例ではない。
- スキルは Spark Lv9、Fireball Lv9、Arctic Armour Lv9。通常パッシブ6点。Pure Energy (`2254`) と Attribute (`56216`、Strength 指定) を含む。
- stdio MCP で各メインスキルを明示してから export。コードをデスクトップの「Import to a new build」で読み込み、画面の Full DPS・Spirit を確認した。デスクトップ自身の Generate / Copy で再生成したコードをデコードして、クラス、レベル、全割り当て ID、属性指定、全ジェム構成と PlayerStat を比較した。外部への Share は使用していない。

| メインスキル | MCP Full DPS | デスクトップ再生成 Full DPS | デスクトップ画面 | Spirit 予約 / 総量 | PlayerStat 一致数 |
|---|---:|---:|---:|---:|---:|
| Spark | 43.6 | 43.6 | 43.6 | 30 / 60 | 102 / 102 |
| Fireball | 55.794479997927 | 55.794479997927 | 55.8 | 30 / 60 | 103 / 103 |

両構成で Life 1,075、Energy Shield 527、STR 12 / DEX 7 / INT 25。デスクトップで再生成した XML でも `56216` が `strNodes` に残った。デスクトップの Pure Energy ツールチップは `30% increased maximum Energy Shield` / `+10 to Intelligence` で、MCP の ID `2254` の索引結果と一致した。Attribute の ID と Strength 指定は再出力 XML で確認した。

自動検証: `uv run --locked --extra overlay pytest -q` はローカルの合成ビルドを `POE2_ADVISOR_TEST_BUILD` に指定して **62 件成功、スキップなし**。テンプレートは19武器構成 × 4レベル帯 × 2種類の152通りを固定版エンジンで再計算し、全件成功した。

PoB2 デスクトップのツリー上部の分母（最大123通常点、各武器セット24点）はエンドゲーム最大値。MCP の Act 3 / Lv65 の現在予算（通常76点、武器セット12点）とは表示の意味が違う。割り当て済み通常点は両方6点で一致した。
