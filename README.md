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

`fixture NAME` 装入期初并列出请求，`fixture NAME --show` 仅打印夹具内容。自建场景用 `init --file SEED.json`。`reactor`、`gas`、`chp`、`run` 都提供 `step --file REQUEST.json` 和 `show SCENE [--version N]`，分别对应四种固定场景模式。`show` 默认展示当前快照及该拍回执；版本 0 的回执为 `null`。`audit [SCENE] [--version N]` 重算指定场景或全部场景；`audit --batch PLAN.json` 办理带额度的联合场景批量核签（见下节）。退出码为 0（已入账或正常查询，包括领域拒投、旁路等已记账事件；批量办理中额度用尽导致的待核也属正常回执）、2（输入或前置条件拒绝）、3（数据库故障或忙）、4（审计差异；批量回执中任一账发现不符）。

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

### 批量联合复算（`audit --batch`）

交班会上只来得及复算几拍时，可用批量方式在**同一次只读账库视图**内核对一组 `run` 联合场景。计划文件为严格 JSON（拒绝重复字段、布尔数量和浮点）：

```json
{"quota": 2, "items": [
  {"scene": "A", "version": 2},
  {"scene": "B", "version": 1},
  {"scene": "C", "version": 1}]}
```

`quota` 是本班允许的**单拍联合复算**次数上限（0–100000）；`items` 给出场景名和各自截止版本，`version` 省略时取该场景当前版本；场景必须是联合（`run`）模式且不重复。命令 `python3 -B -m digestion_loop --db "$db" audit --batch plan.json` 输出回执；任一账发现不符时退出码为 4，计划或前置条件被拒时为 2。不带 `--batch` 的 `audit` 行为完全不变。

办理原则固定为 `wave-signature-share:v1`（回执 `principle` 字段标明），不随名单顺序变化：

1. **按拍层推进**：第 1 拍、第 2 拍……逐层办理；参与同拍共用的两份账都必须已各自核到拍前，下一拍的起点是本批自己重算并核对通过的拍后状态，绝不拿待核的拍后快照当起点。
2. **同签合算**：同一拍内，把“拍前完整精确状态（分数按精确值）”与“影响该拍结算的规范化请求字段”（去掉 `scene/key/operation_id/expected_version` 信封）完全相同的待核拍划为一个签名组；每组只做一次 `model.advance` 联合复算，组内各账共用物料与能量结果。请求相同、实取体积相同都不能单独构成共用依据——例如冷罐 T=0 与暖罐 T=1 即使申请与实取都是 2 Sm³，原气组分、热值和发电仍不同（2 MJ 对 `5/2` MJ），签名不同就各算一次。
3. **内容定序**：额度不足以办完整层时，优先办理组内账数多的合算组（一次复算推进最多的账），同数按签名键排序；计划名单顺序只决定回执中场景的排列。
4. **各账按身份核对**：共用只省物理计算；每个成员仍用自己的场景身份重绑原气包号（`场景:raw:拍号`）及其在 `gas.raw`、`chp.fuel` 中的引用，逐项核对余额、分录、快照和回执，截止版本即当前版本时还核对物化状态。
5. **额度与不符**：额度按合算组消耗；额度用尽后未办拍在该账回执中记 `status="pending_quota"`、`through` 为已核拍数、`next_tick` 为待核拍。已算出的组结果对组内全部成员生效，不因额度到顶而浪费。某账遇到不符时保留**首个**不符的 `tick` 与 `field`（路径与单次审计一致，如 `ledger.raw.id`），该账停在不符拍之前；同组其他账的核对与共用计算不受影响。

回执关键字段：`computations`（本批实际联合复算次数）、`quota_remaining`、`groups`（每次复算的 `id/tick/members/shared/signature`）、`decisions`（额度为何花在这些拍上的逐次记录）、`scenes[]`（每账 `cutoff/through/handover/status/failure/next_tick/audited`，其中 `audited[].shared_with` 标明哪一拍用了同组已有计算）以及中文 `allocation_note`。

合成演练的标准回归见 `tests/test_batch_audit.py`：A（冷罐两拍）与 B、C（暖罐各一拍，首拍发电 2 MJ 与 `5/2` MJ）在额度 2 下，一次暖签合算先核完 B、C、再一次核 A 首拍，B、C 交班而 A 缺第二拍；D、E 两拍暖罐账仅 E 期初酸量为 1，首拍酸衰减分别为 0 和 1 须分算，首拍后状态汇合，第二拍一次合算，额度 3 时两账均核完；在交班副本中把 E 第二拍原气分录包号改成 D 的包号、关库重开同额度重办后，D 仍交班，E 停在第二拍 `ledger.raw.id`、已核范围只到第一拍。

后续可扩展方向为多罐分料、停留期分层队列、介质穿透曲线、冷凝液回收、联柜转供、机组部分负荷效率、外供热优先分配和分时电力兑现。
