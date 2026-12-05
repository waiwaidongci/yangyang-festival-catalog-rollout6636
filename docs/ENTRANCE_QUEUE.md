# 两版导览共用入口：团体排队与挪位确认

影展的旧版与新版导览在同一时段共用一组入口。本文档描述在既有
catalog/policy/signals/decisions 服务之上新增的**团体入口排队与并发挪位
确认**子系统，实现于 `service/domain/entrance_queue.py`，通过同一套 CLI 与
HTTP 动作暴露（动作名见 `GET /v1/actions`；规范名之外有大量指向同一处理
函数的别名，如 `register-tour-group`、`rebalance-queue`、
`confirm-tour-group`、`inspect-group-entrance`、`queue-dashboard`）。
端到端演示见 `fixtures/entrance-demo.json`：

```sh
python3 -m service --db state/entrance-demo.sqlite3 demo \
  --scenario fixtures/entrance-demo.json
```

## 业务规则到机制的对应

| 业务规则 | 机制 |
| --- | --- |
| 同一时段按入口容量排队 | 一切分配以 `slot`（时段）为作用域；每个入口有 `capacity`（可容纳人数），容量只按已确认团的 `group_occupancy` 记账。 |
| 一团占足全团名额 | 团是不可分割的块：`size` 为整团人数，优化器只把整团放到一个入口，容量按 `size` 整额扣减，不拆团。 |
| 已确认的团留在原入口 | 确认即把团置为 `confirmed` 并写 occupancy；重排只读取 `status='pending'` 的团；数据库触发器 `tour_group_lock_confirmed` 直接拒绝改写已确认团的入口/状态，`move-group` 对已确认团返回 409 `group_confirmed_locked`。 |
| 新团来时重排待确认的团 | `register-group` 在同一写事务内插入新团后立即调用 `_replan`；也可显式调用 `rearrange-groups`。已确认占用先固定为残量，再对全部待确认团求最优分配。 |
| 沿用导览版本、语种、无障碍要求 | 团持久化 `version/language/accessible`；入口声明 `versions/languages/accessible` 能力。分配只在能力覆盖的入口中进行：版本按规范化精确/数值匹配（`*` 表示不限），语种按主语言标签匹配（`zh-CN` 可匹配 `zh`，支持中文/英文名），无障碍团只能进入 `accessible=1`（或未标楼梯）的入口。重排与挪位都不改写团的需求字段。 |
| 让最多的人排上 | `optimize_assignments` 以「就座总人数」为第一目标做精确分支限界搜索（小规模与穷举一致；带节点预算的安全网保证大实例不卡死，预算命中时返回贪心种子给出的可行最优质量方案）。 |
| 同分优先早登记的团 | 排序键为 `(order_rank, registered_seq, group_id)`：显式 `seq/order` 优先，其次 `registered_at/time`，最后服务端单调登记序号。目标第二维是按登记顺序编码的包含位掩码（早登记团的一位重于所有晚团之和），等价于字典序优先保留早登记团；完全同权的方案再以「尽量不挪动当前提案」和入口编号确定性收口。 |
| 挪位与确认并发，按落账先后定序 | 所有动作都在 Application 的 `BEGIN IMMEDIATE` 写事务内提交，SQLite 写锁把并发调用线性化。`rearrange-groups`/`move-group` 先提交时，确认事务读到的是新入口，`confirm-group` 直接按最新提案确认并在响应中标记 `reconciled`；`confirm-group` 先提交时团已锁定，随后的重排跳过它、显式挪位被拒，入口保留为原入口。每次入口变迁与确认都向 `group_queue_ledger` 写自增 `seq`，可经 `group-move-ledger` 回读落账顺序。 |
| 确认成功后重试不重复占位 | 确认按原号 `group` 做域级幂等：已确认团再次 `confirm-group` 直接回读原入口与原 occupancy，返回 `duplicate=true`，不插入第二条占位；配合 `Idempotency-Key` 时 Application 回执层再去重。 |
| 凭原号回读入口 | `read-group-entrance`（别名 `read-group`/`inspect-group-entrance` 等）以登记原号返回当前入口、状态、需求、版本修订号、迁移台账与占位明细；未知号返回 404 `group_missing`。 |

## 主要动作（规范名）

| 动作 | 作用 | 关键输入 |
| --- | --- | --- |
| `configure-entrances` | 配置某时段的入口容量与能力（upsert），随后重排待确认团 | `slot`,`time`,`entrances:[{entrance,capacity,versions?,languages?,accessible?/stairs?}]`；也接受单入口简写或 `{入口: 容量}` 映射 |
| `register-group` | 登记一个团（原号去重；同号同载荷幂等，异载荷 409），随后全量重排 | `group`,`slot`,`size`,`version`,`language`,`accessible`,`registered_at?/time?`,`seq?`；可内联 `entrances` |
| `rearrange-groups` | 对时段内全部待确认团重新求最优分配并落账挪位 | `slot`,`time?`,`reason?` |
| `move-group` | 把一个待确认团显式挪到指定入口（校验能力与已确认容量） | `group`,`entrance`(目标),`slot?`,`time?` |
| `confirm-group` | 按当前（可能已被并发挪位更新的）提案确认并占容量；重试幂等 | `group`,`time?`,`placement_revision?`,`expected_entrance?` |
| `read-group-entrance` | 凭原号回读入口、状态、需求与迁移/占位 | `group`,`limit?` |
| `entrance-queue-status` | 时段看板：入口容量/已占/待确认预留、团列表、汇总（标量字段已提升到信封顶层） | `slot` |
| `list-groups` | 列出团（可按 `slot` 过滤） | `slot?`,`limit?` |
| `list-group-moves` | 读挪位/登记/确认台账（按 `seq` 倒序分页） | `slot?`,`group?`,`before_seq?`,`limit?` |

输入同时接受常见别名字段：团号 `group_id/group_no/group_number/original_number/number/ticket/code/id`；人数 `people/party_size/members/headcount/count/seats/pax/quota/group_size/num_people`；时段 `time_slot/timeslot/session/period/slot_id`；语种 `lang/locale/language_code/spoken`；无障碍 `is_accessible/accessibility/needs_accessible/wheelchair/step_free`；登记顺序 `registered_at/arrived_at/at`、`seq/order/registration_order/priority`。响应在规范字段之外同时带回别名（如 `entrance_id/gate`、`people/headcount`、`locale`、`state`、`revision`），并重排/看板响应同时提供 `assignments`（行列表）与 `assignment_map`/`placements`（团号→入口映射）。

## 持久化与事务

新增表 `queue_entrance`、`tour_group`、`group_occupancy`、`group_queue_ledger`
（及 `tour_group_slot_order`、`group_queue_ledger_group` 索引），由
`entrance_queue.configure(db)` 在 Storage 初始化时建立，与既有 catalog/
policy/signals/decisions 表共用同一 SQLite 文件、WAL 与外键开关。

- `group_occupancy` 以 `group_id` 为主键，一团至多一条占位；`AFTER INSERT`
  触发器按入口汇总容量，超限 `RAISE(ABORT)`；确认动作另有显式容量检查并
  转成 409 `entrance_capacity`，业务拒绝完整回滚当前动作与审计。
- `tour_group_lock_confirmed` 触发器保证已确认团的入口/状态不可被任何
  后续更新改动；重排 SQL 本身也只更新 `status='pending'` 的行。
- 写动作（`configure-entrances`、`register-group`、`rearrange-groups`、
  `move-group`、`confirm-group` 的全部别名）登记在
  `workflow.REPLAY_ACTIONS`，可配合 `Idempotency-Key` 重放；域自然键
  （团号、occupancy 主键、台账自增序）提供不依赖请求键的幂等。
- 模块可独立使用：`from service.domain import entrance_queue` 后调用
  `entrance_queue.configure(db)` 与各 `(db, data)` 处理函数；
  `group_queue`、`group_entrance`、`queue_groups`、`queue`、`groups`、
  `tour_groups`、`entrances`、`group_allocation`、`entrance` 为同名兼容
  门面，转引同一实现与 `ACTIONS`。

## 边界与口径

- 容量、人数、时间、序号均为有界整数（容量/人数 1..1_000_000，配置入口
  1..64，能力令牌每表 1..16 个）；布尔字段拒绝 `true` 以外的类型混用，
  别名字符串（`yes`/`无障碍` 等）按宽松规则解析。
- 求最优时已确认占用从入口容量中先扣除；待确认团之间的提案分配不预占
  容量，确认时再以已确认占用为准做原子校验，因此并发下不会超卖。
- 无法进入任何兼容入口的团保持 `pending` 且 `entrance=null`（计入
  `summary.unplaced`/`people_unplaced`）；对其确认返回 409
  `group_unplaced`，扩容或重排获得提案后即可确认。
- 不同时段（`slot`）的容量、登记顺序与台账完全隔离。
