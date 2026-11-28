# 巡展曝光额度服务

脆弱纸本的“照度 × 分钟”曝光预算与实际展出核销服务。Python + FastAPI + SQLite。
在原有无押金预约之上，新增**押金借展**：借展人先交一笔正整数押金，只有“占额成功
且外部支付网关确实收妥押金”才得到可开柜的预约。

照度单位与每保护期预算全部由馆方录入，服务不做任何文物安全标准推断。

## 运行

```bash
python3 -m pip install -r requirements.txt

# 主服务；支付网关地址由配置提供（环境变量），它是独立 HTTP 服务，
# 不参与本服务的 SQLite 事务。
EXHIBITION_DB=exhibition.db \
PAYMENT_GATEWAY_URL=http://127.0.0.1:8081 \
PAYMENT_GATEWAY_TIMEOUT=5 \
python3 -m uvicorn app.main:app --reload

# 本地、自带持久化状态的支付网关替身（不接真实资金渠道），用于开发与测试：
GATEWAY_DB=/tmp/gateway_double.db python3 -m tests.gateway_double --port 8081

python3 -m pytest -q
```

## 押金借展如何保证“钱”与“预约”始终对应

两条铁律：

1. **绝不在数据库事务内调用支付网关。** 每次网关调用都发生在两个短 SQLite 事务
   之间，因此网关慢或阻塞时不会持有本服务的写锁，其他纸本的预约、开柜、核销照常
   完成。
2. **每一次本地状态迁移都是短而幂等的事务。** 每个网关操作连同其幂等键
   （`operation_key`）先落库；超时和 5xx 一律记为“结果未知”而**不是**“失败”，之后
   以网关 `GET /operations/{id}` 为权威结果对账。任何步骤重复执行都收敛到同一结果。

### 请求生命周期

```
charging（收款已发起 / pending / 结果未知）
  ├─ 收款失败      → payment_failed：无预约、不占任何曝光额度、无退款
  └─ 收款成功
        ├─ 占额成功 → reserved：恰好一笔可开柜预约
        │     展段全部 closed/canceled/suspended
        │       → refunding → refunded（或 refund_failed 后重试）
        └─ 占额失败 → 不预约、不占额，同事务内发起全额退款 → refunded
```

- 提交接口可先返回 **202 处理中**；每个请求号（`request_key`）最终只会落为：
  一笔可查询的押金预约，或“无预约且未收款 / 已全额退款”，不会重复预约或重复扣款。
- 请求号 + 相同参数重复提交返回同一业务；同号参数冲突返回 409。
- 收款成功但回包丢失：本地仍是处理中，网关侧已确有该操作；用同一幂等键重复 POST
  找回同一 `operation_id`，再以 GET 对账，预约照常成立，不产生第二笔收款。
- 已收款却最终无法预约（额度被占、时段冲突等）：占额与发起全额退款在同一本地事务，
  不留下“占住额度却没有预约”的中间态。

### 押金担保与退款规则

押金为**整笔预约**担保：

- 只要该预约还存在 `reserved`（未开始）或 `open`（正在开柜）的展段，就**不能退款**。
- 全部展段都进入 `closed`、`canceled` 或 `suspended` 后，自动产生**全额**退款义务；
  读数更正触发的预算停展同样适用。
- 已经开柜的展段不能为退款而假装关闭（沿用原规则，open 段不可取消/缩短/假闭柜）。
- 退款失败或结果未知时，押金状态显示为 `refund_failed` / `refunding`，**绝不显示为
  已完成**；显式同步会用新幂等键重试，直到网关确认成功。
- 每笔押金至多有一条“未终结”的退款操作（数据库部分唯一索引），重复停展/取消/同步都
  不会多退一次；网关侧还按 `charge_id` 限制累计成功退款不超过收款额，作为第二道防线。
- 开柜入口带押金守卫：只有押金仍处于 `reserved`（持有中）的押金预约可以开柜；退款中、
  退款失败或已退款一律拒绝，杜绝“钱已退而柜子又能开”。
- 历史无押金预约 `deposit_request_id` 为 NULL，生命周期与曝光计算、停展顺序完全不变。

### 支付网关约定与对账

- `POST /charges` 收 `operation_key`、`amount`；`POST /refunds` 收
  `operation_key`、`charge_id`、`amount`；均返回 `operation_id`。
- 同键同内容重复提交返回同一操作；同键不同内容返回 409。
- `GET /operations/{id}` 返回 kind、status（pending/succeeded/failed）、amount，
  成功收款另带 `charge_id`；终态不再改变。**GET 是权威**。
- 网关可能在操作完成后断开连接：超时、5xx 不代表操作未发生，重复 POST 可找回原操作。
- 回调只带 `operation_id`，可能重复、乱序或丢失；服务收到后以 GET 对账，未知 id 仅确认
  不改账。

### 同步与重启恢复

| 接口 | 作用 |
| --- | --- |
| `POST /sync` | 推进所有未完成的收/退款，并补登任何“展段已结清却漏发”的退款义务 |
| `POST /deposit-requests/{id}/sync` | 只推进某一笔押金请求，可反复调用，网关恢复后收敛 |
| `POST /payment-callbacks` | 接收只含 `operation_id` 的回调通知（提示性质，GET 为准） |

所有未决事实都持久化在 SQLite 中：进程重启后对同一数据库调用一次 `/sync` 即可继续
未完成的收款确认、占额与退款，恢复过程不产生重复收款或重复退款。

> **处理中是正常状态。** 网关调用发生在数据库事务提交之后，因此一个刚触发退款的
> 请求，其紧接着的查询可能短暂读到 `refunding`/`charging`；泵会在后台用幂等 POST 与
> 权威 GET 收敛，通常亚秒级完成，查询端点本身也会对已提交操作做一次不阻塞的 GET
> 对账。任何在途或未知状态都不会被显示成“已完成”，需要确定性终态时调用对应
> `.../sync` 即可立即推进到收敛。

## 数据模型

- **纸本 artwork**：`illuminance_unit`（馆方单位字符串）、`budget_per_period`（整数，单位×分钟）。
- **保护期 period**：`[start_minute, end_minute)`，同一纸本内不允许重叠。
- **预约 reservation**：计划整数分钟半开区间 + 承诺最高照度，签发时按保护期边界拆成若干 **展段 segment**；押金预约带 `deposit_request_id`，历史预约为 NULL。
- **读数 reading**：值班员确认的分时实际照度，`reading_key` 为幂等键，可通过 `PUT` 更正。
- **押金请求 deposit_request**：请求号、纸本、时间、最高照度、正整数押金，以及状态、收款/退款操作 id、关联预约 id。
- **网关操作 gateway_operation**：每个 charge/refund 的幂等键、金额、网关 operation_id、charge_id 与本地对账状态（pending/submitted/unknown/succeeded/failed）。

所有预算按“保护期”独立核算，保护期交界不把余量转到下一期。

## 余额公式

对某纸本某保护期：

```
used = Σ 已闭柜展段实际曝光
     + Σ 已开柜展段当前计费
     + Σ 未开始展段承诺
```

- 已闭柜实际曝光：闭柜区间内已量分钟按实测照度，**未量分钟按本段承诺最高照度**；开柜前不计。
- 已开柜当前计费：`max(整段承诺, 已录读数)`，因此提前收到部分低照度**不能**释放后续未闭柜时段。
- 停展 / 取消的展段不计费。

开柜、回补读数和承接新预约（放行）都读取这同一份 `ledger`。押金借展不改变这套曝光计算。

## 不变式

1. 所有展段必须完整落在已登记保护期内；跨越空白区间的预约整体拒绝。
2. 一笔预约在任一保护期放不下，整笔不签发（不会留下半个预约）。
3. 同一真品的展段不重叠（半开区间，首尾相接允许），且同时最多一个开柜未闭柜展段。
4. 接受预约时拆段并连同其它未结束承诺与已核实实际一并检查。
5. 只有 `reserved` 展段可缩短或取消；已开柜的不能取消、缩短或假装关闭。
6. 读数不得为负、不得互相重叠、不得超出展段/闭柜范围；更正只能替换同键读数。
7. 确认实际高于承诺导致超预算时，按原预约生效顺序（reservation id）贪心保留完整展段：整笔预约拆出的任一期放不下就整笔未开始部分停展，继续尝试其后的预约。
8. 已开柜展段不会被自动关闭；若所在保护期超预算，标记 `manual_review=true` 待人工处理。
9. 停展（suspended）不自动复活；只有 `POST /artworks/{id}/reconcile` 会重新尝试**仍为 reserved** 的展段。
10. 押金预约只有在“网关确已收款且占额成功”后才可开柜；存在未开始或开柜中展段时押金不退，全部结清后自动全额退款；退款未知/失败不得显示为完成，且每笔押金至多成功退款一次。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/artworks` | 登记纸本：单位 + 每期预算 |
| GET | `/artworks/{id}` | 纸本信息 |
| POST | `/artworks/{id}/periods` | 登记保护期 |
| GET | `/artworks/{id}/periods` | 保护期列表 |
| GET | `/artworks/{id}/ledger` | 预算 / 实际 / 承诺 / 余额 |
| POST | `/artworks/{id}/reservations` | 签发无押金预约（自动拆段，历史入口，规则不变） |
| GET | `/artworks/{id}/reservations` | 预约及展段（含 `deposit_request_id`） |
| GET | `/artworks/{id}/segments` | 全部展段 |
| POST | `/artworks/{id}/reconcile` | 重跑停展判定（并补登到期退款义务） |
| GET | `/segments/{id}` | 展段详情（含读数、曝光） |
| POST | `/segments/{id}/open` | 开柜（值班员确认，含押金守卫） |
| POST | `/segments/{id}/readings` | 录入分时实际照度 |
| PUT | `/segments/{id}/readings/{key}` | 更正读数（可触发预算停展与退款） |
| POST | `/segments/{id}/close` | 闭柜核销（可能触发退款） |
| POST | `/segments/{id}/shorten` | 缩短未开始展段 |
| POST | `/segments/{id}/cancel` | 取消未开始展段（全部取消即触发退款） |
| POST | `/artworks/{id}/deposit-requests` | 提交押金借展请求（202，可先处理中） |
| GET | `/artworks/{id}/deposit-requests` | 该纸本的押金请求及关联预约、网关操作、退款状态 |
| GET | `/deposit-requests` | 全部押金请求 |
| GET | `/deposit-requests/{id}` | 单笔押金请求详情 |
| POST | `/deposit-requests/{id}/sync` | 显式推进该笔未完成业务 |
| POST | `/sync` | 推进全部未完成收/退款并补登退款义务 |
| POST | `/payment-callbacks` | 接收只含 operation_id 的网关回调 |

时间单位为整数分钟，区间一律半开 `[start, end)`。押金金额为正整数。
