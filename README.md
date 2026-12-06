# 罐温回路

离线演练台模拟一座虚构处理站的消化、净化、储气与电热联产。采用 Python 3.11+ 标准库和 SQLite，每次 `step` 推进一个场景的一小时。场景初值、物料和公式均为教学模型。

## 启动和演练

在仓库根目录执行。临时目录存放数据库、提取的请求和回执。

```sh
work=$(mktemp -d)
db="$work/shift.sqlite"
python3 -B -m digestion_loop --db "$db" init
python3 -B -m digestion_loop --db "$db" demo > "$work/demo.json"
python3 -B -m digestion_loop --db "$db" run show thermal --version 2
python3 -B -m digestion_loop --db "$db" audit thermal --version 2
python3 -B -m digestion_loop --db "$db" audit
python3 -B -m unittest discover -s tests -v
```

`demo` 依次运行快酸、介质和热反馈三组场景，每组含独立正常对照。重复执行会返回原回执。独立例由同一命令组启动和查账，例如：

```sh
for fixture in reactor-normal reactor-failure gas-normal gas-failure chp-normal chp-failure; do
  python3 -B -m digestion_loop --db "$db" fixture "$fixture" > "$work/fixture.json"
  python3 -B -c 'import json,sys; print(json.dumps(json.load(sys.stdin)["requests"][0]))' \
    < "$work/fixture.json" > "$work/request.json"
  python3 -B -m digestion_loop --db "$db" "${fixture%%-*}" step --file "$work/request.json"
  python3 -B -m digestion_loop --db "$db" "${fixture%%-*}" show "$fixture"
done
```

`fixture NAME` 装入期初并列出请求，`fixture NAME --show` 仅打印夹具内容。自建场景用 `init --file SEED.json`。`reactor`、`gas`、`chp`、`run` 都提供 `step --file REQUEST.json` 和 `show SCENE [--version N]`，分别对应四种固定场景模式。`show` 默认展示当前快照及该拍回执；版本 0 的回执为 `null`。`audit [SCENE] [--version N]` 重算指定场景或全部场景。退出码为 0（已入账或正常查询，包括领域拒投、旁路等已记账事件）、2（输入或前置条件拒绝）、3（数据库故障或忙）、4（审计差异）。

## 文件字段和精度

UTF-8 JSON 对象的标识字段为非空字符串。数量用 JSON 整数，或长度至多 32 的十进制及 `a/b` 字符串。整数部分采用无前导零的十进制写法，最多三位小数，分母为正。输入分数约分前分子和分母均至多 1000000。领域数量非负且最大 1000000，仍须遵守专用范围。版本、拍号、代次用 JSON 整数。重复字段、未知字段、未知批次、布尔数量和 JSON 浮点数一律拒绝。回执把精确数值写成整数或约分后的分数，有气而甲烷为零时比例为 `0`，无气时比例为 `null`。

### 期初文件

`scene` 与 `mode` 必填，`mode` 为 `reactor`、`gas`、`chp` 或 `run`。其余字段按所属领域允许，`run` 使用三域并集。相同期初可重载，已存在的同名异内容期初会被拒绝。所有场景初始版本为 0。

| 适用模式 | 字段和默认值 | 范围及条件 |
| --- | --- | --- |
| 消化、联合 | `S=0, A=0, D=0, T=2` | 可转化物 `S` 为 0–40 U，酸量 `A` 为 0–32 点，快酸格 `D` 为 0–8 点，温态 `T` 为 0–2 |
| 消化、联合 | `feed_state="open"` | `open` 或 `acid_locked` |
| 消化、联合 | `batches=[]` | 元素必填 `id,kg,s,f`，ID 唯一，湿料 `kg` 为 0–1000，且 `0≤f≤s≤1` |
| 气路、联合 | `F=8, J=24` | 介质余额为 0–8 mg 和 0–24 mg |
| 气路、联合 | `filter_generation=1, dryer_generation=1` | 期初介质代次 1–1000000 |
| 气路、联合 | `V=0, x=null` | 期初气量 0–6 Sm³，有气时必填 `x`，比例 0–1 |
| 机组 | `T=2` | 独立机组的教学罐温 0–2 |
| 机组、联合 | `aux_stock=0` | 辅助热库存 0–6 MJ |
| 机组、联合 | `chp_state="ready", fault_generation=0` | `ready` 或 `tripped`，期初故障代次 0–1000000 |

### 单拍请求文件

共有五个必填字段 `scene`、`tick`、`key`、`operation_id`、`expected_version`。拍号 1–10000，期望版本 0–10000，必须等于当前版本，顺序拍号为当前版本加一。请求键识别重试，操作身份识别同一笔实物操作。等值分数及配料顺序差异会规范化。同键同内容优先读取原回执，用新键重复提交原操作身份会被拒绝。

| 适用模式 | 字段和默认值 | 范围及条件 |
| --- | --- | --- |
| 消化、联合 | `feed=[]` | 元素必填 `batch,kg`，引用已启账批次且不得重复，湿重为正 |
| 消化 | `heat` 必填 | `id,mj` 必填，总回热 0–22 MJ |
| 气路 | `raw` 必填 | `id,M,C,sulfur,moisture` 必填，甲烷及二氧化碳加总 0–20 Sm³，杂质各 0–100 mg，零干气的杂质均为零 |
| 气路 | `request=4` | 请求取气 0–4 Sm³ |
| 气路、联合 | `replace_filter,replace_dryer` 缺省即不更换 | 提供要更换介质的当前代次，独立校验 |
| 机组 | `fuel` 必填 | `id,B,x` 必填，可取燃料 `B` 为 0–4 Sm³，有气的 `x` 为 0–1，`B=0` 时为 `null` |
| 机组、联合 | `demand=4, aux=0` | 燃气需求 0–4 Sm³，辅助热请求为 0 或 6 MJ |
| 机组、联合 | `operation="hold"` | `hold`、`trip` 或 `reset`，仅 `reset` 必填 `fault_generation`，引用当前故障代次 |

边界凭证 ID 用于追溯来源，封账身份由场景、拍号、操作身份及请求键确定。联合输入仅允许配料、介质更换、机组操作、需求和辅助热请求。联合罐温、原气和供气均从各域账本推进。

## 决策与单位

| 拍内环节 | 规则 |
| --- | --- |
| 酸态 | `A1=min(32,max(0,A+D−2))`。自然衰减 `min(2,A+D)`，超出 32 的部分单列。达到 4 点锁定，锁定后降至 1 点才解锁。 |
| 混料 | 湿重 `W=Σw` kg，负荷 `L=Σ(w×s)` U，快酸 `Q=Σ(w×f)` 点。要求 `W≤12`、`L≤8`、`S+L≤40`、库存足额且酸态开放。任一条件不符时整份拒投，保留所有理由。实际 `Q` 写入下一拍快酸格，`W−L` 记教学等价湿 kg。 |
| 转化 | 拍初 `T≥1` 时 `R=min(S+L,4)`、甲烷比 `3/4`，否则上限为 2、比例 `1/2`。1 U 转化对应 1 Sm³ 干气，硫 `R` mg、湿 `2R` mg。期末 `S+L−R`。零产也记录原气观测。 |
| 介质 | 更换后代次加一，记录退役余额。两个介质分别扣 `min(余额,负荷)`，任一杂质未清除则整包干气旁路。余额归零且已清除杂质时，本包仍进柜。 |
| 储气 | 净气与柜内气完全混合，`x=M/(M+C)`。先按该比例泄掉超出 6 Sm³ 的体积，再以 `B=max(0,V−2)` 保压。实取按同样比例扣两种气，拍末 `P=100+2V` kPa。独立气路取 `min(request,B)`。 |
| 机组 | `trip` 从就绪跳闸并递增故障代次，`reset` 从跳闸恢复就绪。候选 `u=min(demand,B)`，阻断理由按跳闸、无需求、`u<1` Sm³、`8x<4` MJ/Sm³ 排序。全部通过时取 `b=u`，否则为零。 |
| 电热 | 燃料 `E=8bx` MJ，电能 `E/4` MJ、`5E/72` kWh，回热 `E/2` MJ，损失 `E/4` MJ。辅助热库存足额才扣。回热加实领为 `G`，缺口 `max(0,6−G)`。`K=6T`，散热 `min(6,K+G)`，弃热 `max(0,K+G−18)`，`K1=min(12,max(0,K+G−6))`。`K1/6` 用于下一拍。 |

```mermaid
flowchart LR
  A[拍初整备与酸态裁定] --> B[逐批准入及存量转化]
  B --> C[双介质捕集及混合泄压]
  C --> D[机组选择与气柜核销]
  D --> E[电热结算及辅助热领用]
  E --> F[热反馈与封账]
  F -->|下一拍温态及快酸格| A
```

## 查账和恢复

`scenario` 保存期初、模型版本和当前场景版本。拍初实物来自 `batch_stock`、`reactor_state`、`media_state`、`holder_state`、`chp_state`、`aux_stock`。`event` 保存规范化输入和回执，对每个场景的拍号、操作身份、请求键分别唯一。`feed_entry`、`raw_packet`、`gas_entry`、`media_change`、`energy_entry`、`aux_entry`、`heat_entry` 通过场景与拍号连接事件，回执 `entry_id` 另外包括分录类型。`snapshot` 保存期初和每次封账的全部状态。

查拒投看 `feed.lines` 的申请与实扣、`feed.reasons` 和 `reactor.A/D`。查气体损失看 `gas.raw`、`captured`、`bypass`、`vent`、`withdrawal`，以及 `after.holder.pressure` 区分保压存量和可取量。查热损失看 `chp.loss_mj`、`heat.dissipated/discarded`、`aux.reason`，用下一拍 `raw.heat_source` 回连送热来源。`audit` 从期初按事件重放，核对物料能量平衡及分录、快照、回执，并在审计到最新版本时核对当前物化值。发现差异时返回最早拍号和字段。

同一 SQLite 写事务负责整拍计算、分录、快照和回执。写事务中断后重新打开数据库，以原请求键重试。若事务已提交但响应丢失，重发会取回原回执。未知数据库模式版本或模型版本会被拒绝，重复初始化保留旧账。

三组联合练习可手算核对。例如 `acid` 首拍 `W=8,L=6,Q=6`、存量转化 4 U，下一拍酸量为 4，丙批仓存仍为 4 kg。`media` 首拍柜气从 8 泄到 6，再取 4，期末为 104 kPa。`thermal` 复位拍甲烷比为 `11/16`，燃料为 22 MJ，回热 11 MJ，末温 `5/6`。下一拍领辅助热前的机组回热为 `19/4` MJ，领用 6 MJ 后末温为 `13/8`。

## 热表交接（run 联合账 → 独立 reactor 台）

已封账的 `run` 联合演练可以签出一份热表交接，让只有整兆焦教学热表的独立 `reactor` 场景复做同一段演练。生产逻辑在 `digestion_loop/heat_handoff.py`，交接表、建议、实报和拒收都落在同一个 SQLite 账库；普通 `reactor` 演练与既有四种模式的账不受影响。

### 签发条件

`handoff issue` 从指定 `run` 场景选取**自期初起连续 1–24 拍**的前缀 `--through N`（源场景当前版本不得小于 N），逐拍读热分录 `heat_entry` 的实得 `G`（联合机组实烧回热加实领辅助热的精确分数），并冻结源账的拍初冷热裁决、逐拍投料请求与期初消化/批次库存。签发的整表读数 `x_1..x_N` 必须**同时**满足：

1. 每拍 `x_t` 只能是 `G_t` 的下取整或上取整（`G_t` 为整数时只有该整数）；
2. 任意已办前缀满足 `|Σ_{t≤k} x_t − Σ_{t≤k} G_t| < 1`（严格小于 1 MJ）；
3. 整表合计等于源账合计四舍五入到整兆焦，恰好半兆焦向上；
4. 把整数读数按 `K=6T`、`K1=min(12,max(0,K+x−6))` 逐拍接续结算，每拍拍初 `T≥1` 的冷热裁决与源账一致，且交接结束时的冷热档（第 N 拍末 `T≥1`）与源账一致。温态按每拍真实蓄热接续判定，不用累计供热反推。

满足全部条件的序列不止一条时，按签发原则选一条稳定建议：`--principle deviation`（默认，贴近班报，最小化 Σ|x_t−G_t|，并列时取字典序最小）或 `--principle residual`（优先留热，最大化交接末罐内余热 K=6T，并列再比偏差与字典序）。签发结果的 `issued_plan` 给出 `readings` 与所依据的 `sum_abs_deviation_mj` 或 `residual_heat_mj/end_temperature`，`routes` 同时列出两种原则的首选。**无完整可行建议时命令以退出码 2 返回 `handoff_no_feasible_plan:table_conditions` 或 `...:thermal_adjudication`，且不创建独立场景。**

### 命令流

```sh
work=$(mktemp -d); db="$work/shift.sqlite"
python3 -B -m digestion_loop --db "$db" init
# 装入内置核对账号的期初并取出四拍请求，逐拍跑完源联合账
python3 -B -m digestion_loop --db "$db" fixture handoff-cold-turn > "$work/src.json"
python3 -B - "$work" <<'PY'
import json, pathlib, sys
work = pathlib.Path(sys.argv[1])
doc = json.loads((work / 'src.json').read_text(encoding='utf-8'))
for i, request in enumerate(doc['requests'], 1):
    (work / f'src-req-{i}.json').write_text(json.dumps(request, ensure_ascii=False),
                                          encoding='utf-8')
PY
for t in 1 2 3 4; do
  python3 -B -m digestion_loop --db "$db" run step --file "$work/src-req-$t.json" >/dev/null
done
# 签发具名独立 reactor 场景 bench-cold（默认 deviation 原则）
python3 -B -m digestion_loop --db "$db" handoff issue \
  --source handoff-cold-turn --through 4 --scene bench-cold
# 生成某一拍的 reactor step 请求文件（默认用当前余下建议的表数，可 --mj 覆盖）
python3 -B -m digestion_loop --db "$db" handoff request bench-cold 1 --out "$work/t1.json"
python3 -B -m digestion_loop --db "$db" reactor step --file "$work/t1.json"
# 任意时刻查询：建议、已实报读数、余下建议与完成度
python3 -B -m digestion_loop --db "$db" handoff show bench-cold
python3 -B -m digestion_loop --db "$db" handoff list
```

三个内置交接账号的源账都在 `fixtures/handoff-*.json`：上面的 `fixture` 方式会同时装入期初并返回请求；也可把其中的 `seed` 单独写入文件用 `init --file` 装入，再逐拍 `run step`。

交接期间班组仍用 `reactor step --file` 报实际整表读数。`Store.step` 在写事务内先过交接闸门（`heat_handoff.guard`）：读数必须是该拍 `G` 的相邻整数、前缀累计差合格、投料与冻结请求一致，并且**从已实报累计表量和独立罐态出发仍存在能完成同一份交接的后缀**。接受则正常实记该拍（版本、罐存、批次账、各分录与回执一起提交），`handoff show` 的 `recommendation.pending` 随即给出余下建议；不满足时抛 `handoff_reading_not_adjacent`、`handoff_reading_not_integer`、`handoff_feed_mismatch` 或 `handoff_no_completion:table_conditions|thermal_adjudication:...`，整事务回滚——当拍版本、罐存、批次账和热表累计都留在原处，可用新键重报；交接未办完时，普通 `reactor step` 同样受闸门约束，不能跳拍。交接第 N 拍结清后 `status=complete`，第 N+1 拍起就是普通独立演练（例如示范的第五、六拍）。

### 三个可手算核对的账号

`handoff-cold-turn`（源 G 依次 `22/9, 73/9, 6, 0`）：逐拍总偏差最小的表 `3,8,6,0` 会让第二拍拍初恰为 T=1 而误作暖态；唯一同时满足冷热条件的交接是 **`2,9,6,0`**，第二拍按冷态产原气 2 Sm³、甲烷半。

`handoff-two-routes`（源 G 为 `114/7, 468/49, 0, 156/49`，合计 29 MJ）：`deviation` 选 **`16,10,0,3`**（绝对偏差合计 `45/49`，四拍后独立 T=`1/2`）；`residual` 选 **`16,9,0,4`**（末 K=4、T=`2/3`）。办完第一拍 16 后重开账库，第二拍实报 9 会被照收并把第四拍余下建议改为 4（完整 `16,9,0,4`）；报 10 则第四拍仍为 3（`16,10,0,3`）。交接后第五拍给 8 MJ、第六拍不给热且不投料：前者第六拍拍初 T=`5/6` 为冷态、原气 2 Sm³（`x=1/2`），后者第五拍末 T=1、第六拍为暖态、原气 4 Sm³（`x=3/4`）。

`handoff-reject`（源 G 为 `22/3, 242/21, 58/21, 58/21`，合计 24 MJ）：第一拍实收 7 后，第二拍报相邻整数 11 虽使累计差合格、用 `3,3` 能凑足 24 且复现四拍拍初冷热，但独立台交接末温停在 T=1（源账末 T=`58/63` 低于 1），闸门以 `handoff_no_completion:thermal_adjudication:table_completions=1` 拒收，版本停在 1；第二拍改报 12 即可接着结清（建议后缀 `2,3`，末温 `5/6`）。

测试用标准库 `unittest` 覆盖上述账号的建议、实报、重开查询、拒收回滚、改报续办、交接退出后的原气结果、投料/批次/酸态复现、无解不开账、CLI 全流程与源回执可查：

```sh
python3 -B -m unittest tests.test_heat_handoff -v
python3 -B -m unittest discover -s tests -v
```

后续可扩展方向为多罐分料、停留期分层队列、介质穿透曲线、冷凝液回收、联柜转供、机组部分负荷效率、外供热优先分配和分时电力兑现。
