# 巡展曝光额度服务

脆弱纸本的“照度 × 分钟”曝光预算与实际展出核销服务。Python + FastAPI + SQLite。

照度单位与每保护期预算全部由馆方录入，服务不做任何文物安全标准推断。

## 运行

```bash
python3 -m pip install -r requirements.txt
EXHIBITION_DB=exhibition.db python3 -m uvicorn app.main:app --reload
python3 -m pytest -q
```

## 数据模型

- **纸本 artwork**：`illuminance_unit`（馆方单位字符串）、`budget_per_period`（整数，单位×分钟）。
- **保护期 period**：`[start_minute, end_minute)`，同一纸本内不允许重叠。
- **预约 reservation**：计划整数分钟半开区间 + 承诺最高照度，签发时按保护期边界拆成若干 **展段 segment**。
- **读数 reading**：值班员确认的分时实际照度，`reading_key` 为幂等键，可通过 `PUT` 更正。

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

开柜、回补读数和承接新预约（放行）都读取这同一份 `ledger`。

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

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/artworks` | 登记纸本：单位 + 每期预算 |
| GET | `/artworks/{id}` | 纸本信息 |
| POST | `/artworks/{id}/periods` | 登记保护期 |
| GET | `/artworks/{id}/periods` | 保护期列表 |
| GET | `/artworks/{id}/ledger` | 预算 / 实际 / 承诺 / 余额 |
| POST | `/artworks/{id}/reservations` | 签发预约（自动拆段） |
| GET | `/artworks/{id}/reservations` | 预约及展段 |
| GET | `/artworks/{id}/segments` | 全部展段 |
| POST | `/artworks/{id}/reconcile` | 重跑停展判定 |
| GET | `/segments/{id}` | 展段详情（含读数、曝光） |
| POST | `/segments/{id}/open` | 开柜（值班员确认） |
| POST | `/segments/{id}/readings` | 录入分时实际照度 |
| PUT | `/segments/{id}/readings/{key}` | 更正读数 |
| POST | `/segments/{id}/close` | 闭柜核销 |
| POST | `/segments/{id}/shorten` | 缩短未开始展段 |
| POST | `/segments/{id}/cancel` | 取消未开始展段 |

时间单位为整数分钟，区间一律半开 `[start, end)`。
