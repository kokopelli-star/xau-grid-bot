# [kt] ZigZag Break Target v4 — ロジック説明

## 対象ファイル

- `[kt] ZigZag Break Target v4.pine` — 本体（Indicator 版、New Bot Auth 対応アラート送信）
- `[kt] ZigZag Break Target v4 Strategy.pine` — 同一シグナル・フィルタロジックの Strategy 版（TradingView バックテスト検証用）

> 本バージョンは 1 分足 XAUUSD の自動売買運用を主眼に、v3 の「勢いのあるブレイクの行き過ぎを逆張りする（`htfMode="counter"`）」思想を維持しつつ、暴走トレンド・極小ノイズ波・指標スパイク・ロールオーバー・連発往復ビンタを多層フィルタで遮断するよう設計されています。すべての新規フィルタは個別に ON/OFF（または `0=無効`）できます。

---

## 1. 何を狙う戦略か

ZigZag で直近の 1 波（安値→高値、または高値→安値）を特定し、

1. 適度に押し目／戻りを入れた後（既定 30–70%）
2. 元の方向へ**ブレイク**し、かつ 1 段目上位足（既定 3 分足 EMA20）もブレイク方向へ傾いている（`htfMode="counter"`）

とき、「勢いよく伸びたブレイクは波幅の 130–180% ゾーンでいったん息切れする」と仮定して、**到達予想ゾーンで反対方向（逆張り）に仕掛ける**ロジックです。上昇ブレイクなら上のゾーンで **売り（`sell`）**、下降ブレイクなら下のゾーンで **買い（`buy`）** となるため、`waveDir`（`up`/`down`）と `tradeDir`（`sell`/`buy`）は常に逆になります。

```text
                                 ┌────────────┐ 180% (Target High / far)
                                 │  --- mid ---│ 155% (v4 既定 entryEdge="mid")
                                 │ TARGET ZONE│  ← ここで SELL
                                 └────────────┘ 130% (Target Low / near)
        H 3290 ●───────────── break (close > 3290)  ← TP 100%
             /│\      /
            / │ \    /        ← ①押し目 30-70% で ARM（base をスナップショット固定）
           /  │  ●__/         ← ②高値ブレイク確定 → 12項目のフィルタ評価 → ゾーン生成
          /   │
         /    │ range = 60
   L 3230 ●───┘
```

---

## 2. 処理の流れ（状態遷移と 2 スロット管理）

```text
IDLE ──(押し/戻り 30-70%)──> ARMED ──(ブレイク確定 & 12フィルタ通過)──> ZONE (zBuy / zSell 独立) ──(到達/反転 & 再検証通過)──> ENTRY
  ▲                            │                                            │
  └──(起点割れ/N本/逆ピボット)──┘                                            └──(セッション外/SL先着/ボラ急変/深い戻し/期限切れ/差し替え)──> CANCEL
```

### 段階 1: ZigZag で波を作る（非リペイント確定足更新）
- `ta.pivothigh(high, depth, depth)` / `ta.pivotlow(low, depth, depth)` をトップレベルで毎バー評価し、高値・安値が必ず交互に並ぶよう管理します（同種ピボットが連続した場合はより極端な値で上書き）。
- v4 では、ピボットによる状態変数（`curType`, `curPrice`, `curBar`, `prev*`, `waveId`）更新と `zzLine` 描画をすべて **`if confirmed`（`barstate.isconfirmed`）配下**に限定し、リアルタイム中の未確定ピボットによる誤更新を遮断しています。
- ピボットの確定は性質上 `depth` 本遅れます（既定 `depth=10` なら 10 本後）。これは ZigZag 固有の遅延でありリペイントではありません。

### 段階 2: 押し目／戻りを待つ（ARM）
- 確定足ごとに現在の波が最小波幅条件 `waveRange >= atr * minRangeAtr`（既定 `2.0 × ATR`）を満たすか確認し、戻し率 `rNow` が `retraceLo`〜`retraceHi`（既定 `0.30`〜`0.70`）に入った確定足で ARM します。
- ARM 時に `sigDir / sigHigh / sigLow / sigRange / sigHighBar / sigLowBar / sigArmBar` をスナップショット固定し、以降のピボット変動の影響を受けないようにします。

### 段階 3: ブレイク成立または ARM キャンセル
- ARM 中の確定足で `close > sigHigh`（上昇波）または `close < sigLow`（下降波）ならブレイク成立。
- 未ブレイク時は 3 種の無効化条件を順に評価します。
  1. `full_retrace`: 戻し率が `cancelLevel`（既定 `1.00`）以上（起点割れ）
  2. `timeout`: ARM から `maxWaitBars`（既定 `60` 本）経過
  3. `lower_high` / `higher_low`: `sigHigh` を超えられない高値ピボット（上昇波）／`sigLow` を割れない安値ピボット（下降波）の確定

### 段階 4: ターゲットゾーン生成と独立 2 スロット（`zBuy` / `zSell`）
- 起点から `targetLo`（130%）〜`targetHi`（180%）、`slExt`（210%）、`tpExt`（100%）、`staleLevel`（70%）を算出し、12 項目のフィルタを評価します。
- `buy` と `sell` は独立した 2 つのスロット（`zBuy` / `zSell`）で保持されます。`zoneQueue="replace"` 時は**同じ発注方向の旧ゾーンのみ**を `superseded` で差し替え、逆方向の待機ゾーンは維持します。

### 段階 5: ライフサイクル評価順（`f_lifecycle`）
`z.active and confirmed and bar_index > z.startBar` を満たす確定足で、以下の厳密な順序で評価します。

1. **到達フラグ更新**: ゾーン手前エッジに到達（`reached`）したら `z.touched := true`。
2. **セッション外即失効**: `cancelOnSessEnd and not sessOk` なら即キャンセル（`reason="session_blocked"`）。
3. **SL 先着チェック（エントリーより優先）**:
   - `confirm` モード: ヒゲ含め SL に到達（`blown`）していれば、同足で反転足が確定してもエントリーせず `sl_before_entry` でキャンセル（v3 バグ修正）。
   - `touch` モード: 始値ギャップで既に SL を超えている場合（`gapBlown`: `isSell ? open >= z.sl : open <= z.sl`）は `sl_before_entry` でキャンセル。
4. **エントリー候補判定 & 価格健全性・実測 RR 検証**:
   - `touch`: `hitEntry and rsiOk` → `fPrice := z.entry`
   - `confirm`: `z.touched and inside and (bearRev / bullRev) and rsiOk` → `fPrice := close`
   - 健全性チェック: `fPrice` が厳密に `z.tp` と `z.sl` の間にあること（`priceValid`）、および実測 RR（`rrActual = |fPrice - z.tp| / |z.sl - fPrice|`）が `minRR` 以上であることを検証。不成立なら `fire := false`。
5. **環境再検証 → `entry` 発火**:
   - `useEntryRecheck == true` かつ `not sessOk` → `cancel`（`reason="session_blocked"`）
   - `useEntryRecheck == true` かつ `not envVolOk` → `cancel`（`reason="volatility_spike"`）
   - 通過すれば `entry` アラート送信（`rr` には実測値 `rrActual` を出力）、枠を黄色に変更、`z.active := false`。
6. **未発火時の失効判定**: `blown`（`sl_before_entry`）/ `stale`（`stale`）/ `expired`（`expired`）のいずれかで `cancel`。

---

## 3. v3 → v4 の主な変更点

### 3-1. 既存入力パラメータの既定値変更（1 分足 XAUUSD 推奨値）

| パラメータ | v3 既定 | v4 既定 | 変更の狙い |
|---|---|---|---|
| `minRangeAtr` | `0.0` | **`2.0`** | 極小ノイズ波・スプレッド負けゾーンを事前除外（`0` で無効） |
| `entryEdge` | `"near"` | **`"mid"`** | v3 の RR `0.375` 構造を改善し RR `1.00` へ引き上げ（詳細は第 6 章） |
| `minRR` | `0.0` | **`0.8`** | RR 崩壊設定や `confirm` モードでの劣化エントリーを自動遮断 |
| `useCancelSL` | `false` | **`true`** | SL 先着・ギャップ貫通時の安全弁を有効化 |
| `useExpire` | `false` | **`true`** | 古い放置ゾーンでの事故エントリーを防止 |
| `zoneValidBars` | `30` | **`45`** | 1 分足で 45 分有効（実用的な到達待機時間） |
| `useCancelStale` | `false` | **`true`** | 波の 70%（`staleLevel=0.70`）まで深く戻された前提崩壊ゾーンを破棄 |
| `exSessOn` | `false` | **`true`** | NY ロールオーバー時のスプレッド急拡大を既定除外 |
| `exSessSpec` | `"2130-2300"` | **`"1645-1815"`** | NY クローズ前後 15 分＋アジアオープン直後 15 分 |
| `tzIn` | `""` | **`"America/New_York"`** | 米国夏冬時間（DST）へ自動追従 |
| `sessSpec` | `"0000-2400"` | **`"0200-1630"`** | `useSess=false` 維持。ON にするだけでロンドン開場〜NY クローズ前へ限定可能 |

> 維持された主要既定値: `depth=10`, `retraceLo=0.30`, `retraceHi=0.70`, `targetLo=1.30`, `targetHi=1.80`, `slExt=2.10`, `tpExt=1.00`, `staleLevel=0.70`, `zoneQueue="replace"`, `htfMode="counter"`, `htfTf="3"`, `htfLen=20`, `atrLen=14`, `maxAtrPct=0.0`, `alertVer="2.0"`。

### 3-2. 新規追加フィルタ（4 グループ・全 8 項目、すべて個別 ON/OFF 可）
1. **上位足 ADX 上限**（`5b`・既定 ON）— 指標級の一方通行トレンド（暴走相場）への逆張りを回避
2. **2 段目上位足 大局 EMA ガード**（`5b`・既定 OFF）— 15 分足などの大局トレンドに対する正面逆張りを回避
3. **最小 SL 距離ガード**（`5c`・既定 ON）— スプレッド・ノイズで刈られる極狭 SL ゾーンを除外
4. **ATR 急拡大スパイク比上限**（`5c`・既定 ON）— `ATR / SMA(ATR)` 急上昇中の指標スパイク相場を除外
5. **ブレイク足オーバーシュート除外**（`5d`・既定 ON）— 既に到達済みの大陽線／大陰線ブレイクを除外し、`bar_index > z.startBar` 乖離を解消
6. **エントリー時 RSI 過熱確認**（`5d`・既定 OFF）— ゾーン到達時に RSI 過熱（買われ過ぎ／売られ過ぎ）を確認してからエントリー
7. **エントリー時環境再検証**（`5e`・既定 ON）— 待機中にセッション外やボラ急変へ突入した場合の発注遮断（`cancelOnSessEnd` でセッション外即失効も選択可）
8. **連発防止クールダウン**（`5e`・既定 ON）— 短時間の連続ゾーン生成／連続エントリーによる往復ビンタを抑制

### 3-3. エッジケース・非リペイント堅牢化
- ZigZag コアの状態更新・ライン描画を `barstate.isconfirmed` 限定化
- 設定整合性チェック `levelsOk` を追加（設定逆転時は `reason:"levels"` で安全遮断、パネルに `INVALID CFG` 表示）
- `confirm` モードの SL 先着優先修正、`touch` モードの始値ギャップ SL 貫通ガード追加
- エントリー価格健全性（`priceValid`）と実測 RR（`rrActual`）検証・出力
- ステータスパネルを 9 行 → **14 行**へ拡張

---

## 4. 新規フィルタの詳細・計算式・推奨調整方法

すべての上位足参照（`request.security`）は確定足 `[1]` と `lookahead=barmerge.lookahead_off` を使用しており、非リペイントです。

### 4-1. 暴走トレンド回避（グループ `5b`）

#### ① 上位足 ADX 上限（`useAdxFilter`, 既定 `true`）
- **狙い**: `htfMode="counter"` は「勢いのあるブレイク」を狙うため、5 分足レベルで一方通行の暴走トレンド（経済指標発表・トレンド相場）に入ると連続 SL を踏みやすくなります。ADX 上限で「適度な勢い」と「暴走トレンド」を切り分けます。
- **計算式**:
  ```pine
  f_adxPrev(int len) =>
      [_, _, adxVal] = ta.dmi(len, len)
      adxVal[1]
  htfAdx = request.security(syminfo.tickerid, adxTf, f_adxPrev(adxLen), lookahead=barmerge.lookahead_off)
  adxOk  = not useAdxFilter or not adxTfOk or na(htfAdx) or htfAdx <= maxAdx
  ```
- **推奨調整**: 既定 `adxTf="5"`, `adxLen=14`, `maxAdx=32.0`。慎重に絞るなら `25〜28`、機会を増やすなら `35〜40`。チャート足より短い足を `adxTf` に指定した場合は安全側（`n/a (tf)`、フィルタスルー）になります。

#### ② 2 段目上位足（大局）EMA ガード（`useMacroFilter`, 既定 `false`）
- **狙い**: 1 段目上位足（3m EMA20）が短期の勢いを見るのに対し、2 段目上位足（既定 15m EMA50）で大局方向を確認し、「大局上昇中の逆張りショート」等の正面衝突を避けます。
- **計算式**:
  ```pine
  [macroClose, macroEma] = request.security(syminfo.tickerid, macroTf, [close[1], ta.ema(close, macroLen)[1]], lookahead=barmerge.lookahead_off)
  macroTrend = not macroTfOk or na(macroClose) or na(macroEma) ? 0 : macroClose > macroEma ? 1 : macroClose < macroEma ? -1 : 0
  macroOk = not useMacroFilter or not macroTfOk ? true :
      macroMode == "avoid_against" ? (tradeDirS == "sell" ? macroTrend <= 0 : macroTrend >= 0) :
      (tradeDirS == "sell" ? macroTrend < 0 : macroTrend > 0)
  ```
- **推奨調整**: 既定は母数確保のため OFF。トレンド相場のドローダウンが大きい場合は ON（`macroMode="avoid_against"`、`macroTf="15"` または `"60"`）にして IS/OOS で比較してください。

---

### 4-2. ボラティリティ / 最小 SL 距離（グループ `5c`）

#### ③ 最小 SL 距離ガード（`useMinStop`, 既定 `true`）
- **狙い**: 1 分足 XAUUSD では波幅が小さいと SL 距離が `$0.5` 未満になり、スプレッドと 1 ティックノイズだけで刈られます。ATR 基準と絶対価格基準の大きい方を下限として保証します。
- **計算式**:
  ```pine
  minStopDist = useMinStop ? math.max(na(atr) ? 0.0 : atr * minStopAtr, minStopAbs) : 0.0
  minStopOk   = not useMinStop or math.abs(en - sl) >= minStopDist
  ```
- **推奨調整**: XAUUSD 1m では `minStopAtr=1.0`, `minStopAbs=1.5`（$1.50）。他銘柄（FX 通貨ペア等）へ転用する際は `minStopAbs=0.0` にして ATR 基準のみで運用するか、その銘柄のスプレッド×5〜10 倍程度に合わせてください。

#### ④ ATR 急拡大スパイク比上限（`useAtrSpike`, 既定 `true`）
- **狙い**: 絶対値上限（`maxAtrPct`）は相場の地合い変化に弱いため、直近 ATR と平常時 `SMA(ATR, 50)` の比率で「突発的な指標スパイク」を自動検出して除外します。
- **計算式**:
  ```pine
  atrBase    = ta.sma(atr, atrMaLen)
  atrRatio   = not na(atr) and not na(atrBase) and atrBase > 0 ? atr / atrBase : na
  atrSpikeOk = not useAtrSpike or na(atrRatio) or atrRatio <= maxAtrRatio
  ```
- **推奨調整**: 既定 `atrMaLen=50`, `maxAtrRatio=1.8`。指標前後をより厳しく避けるなら `1.5〜1.6`、東京→ロンドン開場時のボラ上昇を許容するなら `2.0〜2.2`。

---

### 4-3. ブレイク品質 / 過熱確認（グループ `5d`）

#### ⑤ ブレイク足オーバーシュート除外（`useOvershootGuard`, 既定 `true`）
- **狙い**: ブレイク確定足自体がすでにエントリー水準（`entry`）以上まで突き抜けた大陽線／大陰線の場合、Pine は `bar_index > z.startBar` のため同足で `entry` を出せず bot とズレるうえ、指標級の突発スパイクへの逆張り即死を招きます。
- **計算式**:
  ```pine
  refPx         = overshootRef == "zone_near" ? zoneA : overshootRef == "zone_far" ? zoneB : en
  priceOvershot = brokeUp ? close >= refPx : close <= refPx
  bodyTooBig    = maxBreakBodyAtr > 0 and not na(atr) and atr > 0 and math.abs(close - open) > atr * maxBreakBodyAtr
  overshootOk   = not useOvershootGuard or (not priceOvershot and not bodyTooBig)
  ```
- **推奨調整**: 既定 `overshootRef="entry"`, `maxBreakBodyAtr=2.5`。`zone_near` にするとより厳しく、`zone_far` にすると緩くなります。実体ガードのみ切りたい場合は `maxBreakBodyAtr=0.0`。

#### ⑥ エントリー時 RSI 過熱確認（`useRsiFilter`, 既定 `false`）
- **狙い**: ゾーン到達時に「まだ過熱していないジリ上げ／ジリ下げ」ではなく、短期的な買われ過ぎ／売られ過ぎに達した反転候補だけを選別します。
- **計算式**:
  ```pine
  rsiVal    = ta.rsi(close, rsiLen)
  rsiSellOk = not useRsiFilter or na(rsiVal) or rsiVal >= rsiOB or (not na(rsiVal[1]) and rsiVal[1] >= rsiOB)
  rsiBuyOk  = not useRsiFilter or na(rsiVal) or rsiVal <= rsiOS or (not na(rsiVal[1]) and rsiVal[1] <= rsiOS)
  ```
- **動作と注意点**:
  - RSI 未達の足は `entry` を見送り、ゾーン自体は破棄せず待機を継続します。
  - 指値事前置き型の bot（`zone` イベント受信時点で即指値を置く構成）では RSI 条件を事前反映できないため既定 OFF としています。`entry` イベントを受けて成行発注する運用や、`entryMode="confirm"` と併用する場合に ON にして検証してください。

---

### 4-4. エントリー時環境再検証 & クールダウン（グループ `5e`）

#### ⑦ エントリー時環境再検証（`useEntryRecheck`, 既定 `true` / `cancelOnSessEnd`, 既定 `false`）
- **狙い**: ゾーン生成時は正常環境でも、待機中に NY ロールオーバーや急激なボラティリティ拡大へ突入した瞬間に約定してしまう事故を防ぎます。
- **動作**:
  - `useEntryRecheck=true`: `entry` 発火タイミングで `not sessOk` なら `cancel (reason="session_blocked")`、`not envVolOk`（`atrOk and atrSpikeOk` 不成立）なら `cancel (reason="volatility_spike")` を送信して発注を阻止します。
  - `cancelOnSessEnd=true`: エントリー到達前でも、セッション外に入った最初の確定足で待機ゾーンを即 `session_blocked` でキャンセルします（指値事前置き型 bot の安全性をさらに高めたい場合に ON 推奨）。

#### ⑧ 連発防止クールダウン（`useCooldown`, 既定 `true`）
- **狙い**: `zoneQueue="replace"` と独立 2 スロットの組み合わせは機会損失を減らす反面、乱高下相場で短時間に連続差し替え・連続損切り（往復ビンタ）を起こすリスクがあります。
- **計算式**:
  ```pine
  cdRefBar   = cooldownScope == "all" ? lastAnyEventBar : (tradeDirS == "buy" ? lastBuyEventBar : lastSellEventBar)
  cooldownOk = not useCooldown or na(cdRefBar) or (bar_index - cdRefBar) >= cooldownBars
  ```
- **推奨調整**: 既定 `cooldownBars=15`, `cooldownEvent="entry"`, `cooldownScope="same_dir"`（同方向のエントリー後 15 分間は同方向の新規ゾーンを抑制）。両方向まとめて連発を止めたい場合は `cooldownScope="all"`、ゾーン生成頻度そのものを抑えたい場合は `cooldownEvent="zone"` にします。

---

### 4-5. 設定整合性チェック (`levelsOk`) と 12 フィルタ評価順

ブレイク成立時、以下の 12 項目を上から順に評価します。`zone_filtered` イベントの `reason` は**最初に不成立となった項目**を返します。

| 評価順 | 判定変数 | `zone_filtered.reason` | 成立条件 |
|---:|---|---|---|
| 1 | `levelsOk` | `"levels"` | `retraceHi > retraceLo and targetHi > targetLo and slExt > targetHi and tpExt < targetLo and staleLevel < 1.0` |
| 2 | `sessOk` | `"session"` | 許可セッション内（`useSess`）かつ除外セッション外（`exSessOn`） |
| 3 | `trendOk` | `"trend"` | 1 段目上位足トレンド（`htfMode`: `off` / `counter` / `align` / `align_strict`） |
| 4 | `adxOk` | `"adx"` | 暴走トレンド回避（`htfAdx <= maxAdx`） |
| 5 | `macroOk` | `"macro_trend"` | 2 段目上位足大局 EMA（`useMacroFilter`） |
| 6 | `atrOk` | `"atr"` | `ATR / close * 100 <= maxAtrPct` |
| 7 | `atrSpikeOk` | `"atr_spike"` | `ATR / SMA(ATR) <= maxAtrRatio` |
| 8 | `minStopOk` | `"min_stop"` | `|entry - sl| >= minStopDist` |
| 9 | `overshootOk` | `"overshoot"` | ブレイク足終値が基準価格未到達 かつ 実体幅 `<= maxBreakBodyAtr × ATR` |
| 10 | `rrOk` | `"rr"` | `rr >= minRR` |
| 11 | `cooldownOk` | `"cooldown"` | 直近イベントから `cooldownBars` 本以上経過 |
| 12 | `slotOk` | `"slot"` | `zoneQueue == "replace"` または同方向スロット空き |

---

## 5. 全入力パラメータ一覧（既定値リファレンス）

| グループ | 変数名 | v4 既定値 | 対象 | 説明 |
|---|---|---|---|---|
| `0. 検証期間` | `useRange` / `startTs` / `endTs` | `false` / 2020-01-01 / 2030-01-01 | Strategy のみ | IS/OOS 期間分割 |
| `0b. サイジング` | `qtyMode` / `riskPct` / `fixedQty` | `"risk"` / `1.0` / `1.0` | Strategy のみ | リスク%または固定数量 |
| `0b. サイジング` | `maxLev` / `maxHold` | `10.0` / `0` | Strategy のみ | レバレッジ上限 / 最大保有バー数 |
| `1. ZigZag / 波` | `depth` / `minRangeAtr` / `showZZ` | `10` / `2.0` / `true` | 共通 | ピボット深さ / 波最小サイズ / ZZ描画 |
| `2. リトレース / ターゲット` | `retraceLo` / `retraceHi` | `0.30` / `0.70` | 共通 | ARM 押し戻し範囲 |
| `2. リトレース / ターゲット` | `targetLo` / `targetHi` / `allowRearm` | `1.30` / `1.80` / `false` | 共通 | ターゲットゾーン範囲 / 再ARM許可 |
| `3. リトレースの無効化` | `useCancelFull` / `cancelLevel` | `true` / `1.00` | 共通 | 起点割れキャンセル |
| `3. リトレースの無効化` | `useCancelTimeout` / `maxWaitBars` | `true` / `60` | 共通 | N 本経過タイムアウト |
| `3. リトレースの無効化` | `useCancelPivot` | `true` | 共通 | 逆方向ピボットキャンセル |
| `4. 執行ルール` | `entryMode` / `entryEdge` | `"touch"` / `"mid"` | 共通 | エントリー方式 / 指値位置 |
| `4. 執行ルール` | `slExt` / `tpExt` | `2.10` / `1.00` | 共通 | SL 拡張率 / TP 拡張率 |
| `4. 執行ルール` | `tpMode` | `"fixed"` | Strategy のみ | 利確方式（`fixed` / `opp_zone_touch` / `opp_zone_signal`） |
| `4. 執行ルール` | `useCancelSL` / `useExpire` / `zoneValidBars` | `true` / `true` / `45` | 共通 | SL 先着失効 / 期限切れ失効 |
| `4. 執行ルール` | `useCancelStale` / `staleLevel` | `true` / `0.70` | 共通 | 深い戻しによるゾーン破棄 |
| `4. 執行ルール` | `minRR` / `pinWick` / `zoneQueue` | `0.8` / `0.6` / `"replace"` | 共通 | 最小 RR / 反転ヒゲ比率 / 待機重複処理 |
| `5. フィルタ` | `htfMode` / `htfTf` / `htfLen` | `"counter"` / `"3"` / `20` | 共通 | 1 段目上位足トレンドフィルタ |
| `5. フィルタ` | `atrLen` / `maxAtrPct` | `14` / `0.0` | 共通 | ATR 期間 / ATR% 上限 |
| `5. フィルタ` | `useSess` / `sessSpec` | `false` / `"0200-1630"` | 共通 | 許可セッション |
| `5. フィルタ` | `exSessOn` / `exSessSpec` / `tzIn` | `true` / `"1645-1815"` / `"America/New_York"` | 共通 | 除外セッション / タイムゾーン |
| `5b. 暴走トレンド回避` | `useAdxFilter` / `adxTf` / `adxLen` / `maxAdx` | `true` / `"5"` / `14` / `32.0` | 共通 | 上位足 ADX 上限 |
| `5b. 暴走トレンド回避` | `useMacroFilter` / `macroTf` / `macroLen` / `macroMode` | `false` / `"15"` / `50` / `"avoid_against"` | 共通 | 2 段目上位足大局 EMA |
| `5c. ボラ / 最小SL` | `useMinStop` / `minStopAtr` / `minStopAbs` | `true` / `1.0` / `1.5` | 共通 | 最小 SL 距離ガード |
| `5c. ボラ / 最小SL` | `useAtrSpike` / `atrMaLen` / `maxAtrRatio` | `true` / `50` / `1.8` | 共通 | ATR 急拡大スパイク除外 |
| `5d. ブレイク品質 / 過熱` | `useOvershootGuard` / `overshootRef` / `maxBreakBodyAtr` | `true` / `"entry"` / `2.5` | 共通 | ブレイク足オーバーシュート除外 |
| `5d. ブレイク品質 / 過熱` | `useRsiFilter` / `rsiLen` / `rsiOB` / `rsiOS` | `false` / `14` / `68.0` / `32.0` | 共通 | エントリー時 RSI 過熱確認 |
| `5e. 再検証 / クールダウン` | `useEntryRecheck` / `cancelOnSessEnd` | `true` / `false` | 共通 | エントリー時環境再検証 |
| `5e. 再検証 / クールダウン` | `useCooldown` / `cooldownBars` / `cooldownEvent` / `cooldownScope` | `true` / `15` / `"entry"` / `"same_dir"` | 共通 | 連発防止クールダウン |
| `6. アラート` | `alertZone` / `alertEntry` / `alertCancel` / `alertFiltered` / `alertVer` | `true` / `true` / `true` / `false` / `"2.0"` | Indicator のみ | アラート個別 ON/OFF・バージョン |
| `New bot authentication` | `boxbotToken` | `""`（必須入力） | Indicator のみ | Webhook 認証トークン |
| `7. 描画` | `boxBars` / `maxKeep` / `showFiltered` / `showPanel` | `30` / `100` / `false` / `true` | 共通 | ボックス幅・保持上限・パネル |

---

## 6. RR の数学的注意点とトレードオフ

波幅を `R`、既定値（`targetLo=1.30`, `targetHi=1.80`, `slExt=2.10`, `tpExt=1.00`）としたときの理論 RR と損益分岐勝率（コストゼロ時）は以下の通りです。

| `entryEdge` | エントリー水準 | 利幅（TP まで） | 損幅（SL まで） | 理論 RR | 損益分岐勝率 |
|---|---|---|---|---:|---:|
| `near`（v3 既定） | 130% | `0.30 R` | `0.80 R` | **0.375** | **72.7%**（コスト込み 75〜78% 超） |
| **`mid`（v4 既定）** | **155%** | **`0.55 R`** | **`0.55 R`** | **1.000** | **50.0%** |
| `far` | 180% | `0.80 R` | `0.30 R` | **2.667** | **27.3%** |

### 重要な注意点
1. **v3 の `near` は高勝率依存**: `RR=0.375` では 1 回の損切りを取り返すのに約 2.7 連勝が必要となり、スプレッドやスリッページが乗る 1 分足では期待値が非常に厳しくなります。
2. **深押し時の逆選択リスク（Adverse Selection）**: 一方で、`mid`（155%）や `far`（180%）まで深く伸びる相場は「単純な行き過ぎ」よりも「本格的なトレンド発生」の比率が高まる傾向があり、理論 RR が高くても勝率が想定以上に落ちる場合があります。
3. **必ず Strategy 版で比較すること**: したがって、v4 既定の `entryEdge="mid"`（RR 1.00）を基準としつつ、`entryEdge="near"`（必要なら `tpExt=0.80` / `slExt=1.90` などで RR を改善した組み合わせ）および `entryEdge="far"` を **IS/OOS 分割バックテストで必ず実測比較**してください。

---

## 7. 自動売買アラート設定・JSON 仕様（`box-reversal-bot` 互換）

### 7-1. 認証エンベロープ（`f_boxbot_envelope`）
- `v4.pine` は v3 と完全同一の `boxbotToken` 検証および `f_boxbot_envelope` を使用します。
- 送信される Webhook 本文は以下の形式です。
  ```json
  {"auth_token":"<boxbotToken>","payload":{ ...イベントJSON... }}
  ```
- `boxbotToken` は 32〜128 文字の URL-safe ASCII（`^[A-Za-z0-9_-]{32,128}$`）のみ許可され、未入力・不正時は `runtime.error` で停止します。**トークンはソースコードに直書きせず、必ず TradingView のインジケーター設定画面から入力してください。**

### 7-2. TradingView アラート作成手順
1. チャートに `[kt] ZigZag Break Target v4 - New Bot Auth` を追加（チャート時間足は上位足 `htfTf` / `adxTf` / `macroTf` 以下に設定。既定なら 1 分足）。
2. 設定画面の **New bot authentication → New bot webhook token (private)** にトークンを入力し、各パラメータを確定。
3. TradingView のアラート作成画面で、条件に **`[kt] ZigZag Break Target v4 - New Bot Auth`** → **`Any alert() function call`** を選択。
4. 通知タブで Webhook URL を指定して作成（アラートメッセージ欄は空のままで構いません。`alert()` の出力がそのまま送信されます）。

### 7-3. 4 種イベント JSON と v3 互換性
`zone`（23 キー）／`entry`（13 キー）／`cancel`（8 キー）／`zone_filtered`（20 キー）のキー集合・型・順序は **v3 と 100% 同一**です（厳格スキーマ bot との互換性維持のため未知キーは追加していません）。

| `event` | 役割 | v4 での主な仕様・追加値 |
|---|---|---|
| `zone` | ゾーン生成通知（指値準備） | v3 と完全同一の 23 キー。`useCancelStale=true` 時は `stale` 価格、`useExpire=true` 時は `valid_bars` / `valid_until` に値が入る |
| `entry` | 発注トリガ（到達または反転確定） | v3 と完全同一の 13 キー。`rr` は実測エントリー価格ベースの `rrActual` を出力 |
| `cancel` | ゾーン失効通知 | `reason` に既存 4 種（`superseded` / `sl_before_entry` / `stale` / `expired`）に加え、v4 で **`session_blocked`** / **`volatility_spike`** の 2 種を追加 |
| `zone_filtered` | フィルタ除外通知（**発注対象外**） | `alertFiltered=true` 時のみ送信（`id: null`）。`reason` は 12 種（`levels` / `session` / `trend` / `adx` / `macro_trend` / `atr` / `atr_spike` / `min_stop` / `overshoot` / `rr` / `cooldown` / `slot`）。bot 側は必ず読み捨てること |

```json
{"ver":"2.0","event":"zone","id":"12","symbol":"XAUUSD","tf":"1","time":1754006400000,
 "wave_dir":"up","trade_dir":"sell","entry_mode":"touch",
 "zone_min":3308.00,"zone_max":3338.00,"entry":3323.00,"sl":3356.00,"tp":3290.00,"stale":3272.00,"rr":1,
 "base_high":3290.00,"base_low":3230.00,"range":60.00,"atr":1.42,"htf_trend":1,
 "valid_bars":45,"valid_until":1754009100000}
```

### 7-4. チャート表示と 14 行ステータスパネルの見方

| チャートの見た目 | 意味 | 対応イベント |
|---|---|---|
| 赤（sell）／アクア（buy）の実線ボックス | 有効な待機ゾーン（生存中は現在足まで右端を自動延長） | `zone` |
| ボックス枠が**黄色**に変化＋`BUY/SELL @価格` ラベル | エントリー発火 | `entry` |
| **薄い灰色・実線**枠＋`FILTERED` ラベル | フィルタ除外ゾーン（`showFiltered=true` 時のみ描画） | `zone_filtered` |
| **灰色・破線**枠（濃い枠線） | 失効したゾーン | `cancel` |

右上のステータスパネル（14 行: row 0〜13）で全フィルタの稼働状況を一目で確認できます。

| 行 | 項目名 | 表示内容 |
|---:|---|---|
| 0 | `wave_dir` | 現在の ZigZag 波方向（`up` / `down` / `-`） |
| 1 | `base` | 現在の波の安値 / 高値 |
| 2 | `retrace` | 現在の戻し率 |
| 3 | `armed` | ARM 中の波方向（`up` / `down` / `no`） |
| 4 | `wait bars` | ARM からの経過バー数 |
| 5 | `buy zone` | 待機中買いゾーン価格帯（期限有効時は残バー数 `(Nb)`） |
| 6 | `sell zone` | 待機中売りゾーン価格帯（期限有効時は残バー数 `(Nb)`） |
| 7 | `htf trend` | 1 段目上位足トレンド（`up` / `down` / `flat` / `n/a (htf < tf)`） |
| 8 | `htf adx` | 上位足 ADX 値と状態（`off` / `n/a (tf)` / `24.5 (ok)` / `38.2 (HIGH)`） |
| 9 | `macro trend` | 2 段目上位足トレンド（`off` / `n/a (tf)` / `up` / `down` / `flat`） |
| 10 | `atr ratio` | `ATR / SMA(ATR)`（`off` / `1.12x (ok)` / `2.15x (SPIKE)`） |
| 11 | `rsi` | 現在の RSI 値（`off` / `64.3`） |
| 12 | `cooldown` | 残クールダウン（`off` / `wait 8b` / `B:5b / S:ok`） |
| 13 | `session / cfg` | 設定異常時は `INVALID CFG`、正常時はセッション状態（`ok` / `blocked`） |

---

## 8. TradingView バックテスト手順（`v4 Strategy.pine` 活用ガイド）

### ステップ 1: コストとサイジングの設定
1. チャートに `[kt] ZigZag Break Target v4 Strategy` を追加します（トークン入力は不要です）。
2. Strategy の **Properties（プロパティ）** で、利用ブローカーの XAUUSD 1 分足の実測コスト（スプレッド＋手数料相当の `Commission` と `Slippage`）を必ず入力します。コスト 0 のままだと 1 分足の成績は大きく過大評価されます。
3. シグナル純粋性能を比較する際は `qtyMode="fixed"`（`fixedQty=1.0`）で複利影響を排除し、実運用シミュレーション時は `qtyMode="risk"`（`riskPct=1.0`, `maxLev=10.0`）を使用します。

### ステップ 2: v3 相当 vs v4 既定の A/B 比較
- `tpMode` は既定 `"fixed"` のままにします（`v4.pine` と 1 対 1 で比較可能）。
- **ベースライン（v3 相当）**: `minRangeAtr=0.0`, `entryEdge="near"`, `minRR=0.0`, `useCancelSL=false`, `useExpire=false`, `useCancelStale=false`, `exSessOn=false`, および 5b〜5e の新規フィルタをすべて OFF にした成績を記録。
- **v4 既定値**: 全パラメータをリセットして実行し、純損益・Profit Factor・最大ドローダウン・勝率・トレード数を比較します。

### ステップ 3: フィルタ単体の寄与度確認（過剰最適化の防止）
- 新規フィルタ（`useAdxFilter`, `useMacroFilter`, `useMinStop`, `useAtrSpike`, `useOvershootGuard`, `useRsiFilter`, `useEntryRecheck`, `useCooldown`）を **1 つずつ ON/OFF** して、どれが PF と最大 DD 改善に効いているかを切り分けます。
- **統計的母数**: 検証期間内のトレード数が **100 回未満** になる過剰な絞り込みは採用しないでください。

### ステップ 4: IS / OOS 期間分割テスト
1. `0. 検証期間 (IS/OOS 分割用)` で `useRange=true` にし、前半期間（In-Sample）でパラメータを決定します。
2. 決定したパラメータを**一切変更せず**に後半期間（Out-of-Sample）へ切り替え、期待値・PF・最大 DD が崩れないことを確認します。

### ステップ 5: 利確モード (`tpMode`) の比較
- `fixed`（既定）: `tpExt` 水準での固定利確。v4 Indicator 版と完全一致。
- `opp_zone_touch`: 保有中に発生した最初の逆側ゾーン手前エッジ（`targetLo`）を利確指値に設定（含み益側にある場合のみ採用）。
- `opp_zone_signal`: 逆側ゾーン生成時点で成行決済。
- `opp_zone_*` は保有期間が長くなりやすいため、`maxHold`（最大保有バー数）との併用も検証してください。

### Indicator 版と Strategy 版の設計上の差分
- Strategy 版はバックテスト専用のため `boxbotToken` / `f_boxbot_envelope` / `alert*` を含みません。
- Strategy 版は `pyramiding=0` の単一建玉運用のため、建玉保有中（`strategy.position_size != 0`）も ARM・ブレイク・`opp_zone_*` 判定は継続しつつ、新規エントリー発注のみノーポジ時に限定しています。
- `entryMode="touch"` かつ `useRsiFilter=false` 時は指値注文（`limit=z.entry`）で待機し、`useEntryRecheck=true` 時はセッション外・ボラ急拡大に入った確定足で事前キャンセルします。`useRsiFilter=true` 時は確定足で RSI 条件を確認してから成行約定（`process_orders_on_close=true`）となるため、実約定価格 `close` に対して価格健全性・実測 RR を検証します。
