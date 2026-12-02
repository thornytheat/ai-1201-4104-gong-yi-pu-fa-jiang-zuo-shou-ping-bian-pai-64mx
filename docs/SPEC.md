# 公益普法讲座首屏编排接口与数据

以文本相关度、发布时间和报名紧迫度为基础，按讲师限制首屏重复并为新场次保留机会。

## 请求与回复

`POST /api/talks/frontpage` 传入 `query`、整数 Unix 秒 `at`、可选 `request_id`、`limit`、`revision`、`previous` 和 `options`。`neighborhood` 选择查询区，示例用 `river`。`options.attendance_need` 可加边界条件。`audience_track_filter` 只能选择发布配置登记的来源。完整可运行请求在 `sample_data/request.json`。

输出结果包含判定时刻、发布版、当前生效版、状态、候选脱落原因与结果凭据。每个 `opening_session` 都指向明确的行版本。业务测量字段可随记录携带 `expected_turnout`、`booking_lead_minutes`、`translation_capacity`、`seating_delay_minutes`。额外计算值 `available_supported_seats` 的单位是 `seats`，并注明规则版本和参与计算的观察批次。

搜索尽量使用发布版与请求时刻确定的输入。相同请求标识携带不同内容或跨当前版本重放时返回 409。分页游标随目录版本失效。问答引用以 Unicode 字符位置切取原文。

## 旧回执续签

排班员从检索入口（或专用续签入口）引用本人领取过的首屏回执办理续签，用返回的新回执交接报名。`POST /api/receipts/renew`（别名 `/api/talks/renew`、`/api/receipts/renewal`、`/api/talks/renewal`、`/api/renewals`）与 `POST /api/talks/frontpage` 携带 `renew`/`renewal`/`renewal_id` 标记时走同一续签流程；CLI 为 `python3 -m civic_talks renew <请求文件>`（`renewal` 同义），身份取 `--subject`/`--role`。续签与检索一样按读者身份读取，不要求操作员令牌。

续签请求接受 `renewal_id`（幂等键；缺省时取请求自身 `request_id`，兼容 `renew_request_id`、`operation_id`）、旧回执引用 `old_request_id`（兼容 `old_receipt_id`、`source_request_id`、`previous`、旧回执自身的 `request_id`）或 `old_receipt` 摘要、可选整数 `at`（缺省用旧回执的判定时刻）。请求体也可以直接是整张旧回执 JSON。

旧回执在 `issued` 中按 `(request, principal)` 查找，`principal` 是调用者身份的规范化键：查不到本人领过的旧回执时返回 404 `renewal-receipt-not-found` 且不写续签记录，续签不生效；摘要与已存回执不一致返回 409 `renewal-receipt-mismatch`。同一 `renewal_id` 携带不同内容或不同调用者返回 409 `renewal-id-in-use`；同一续签请求在目录换版后重试，始终返回首次落账的新回执（`receipt_renewals` 账本），续签只生效一次。

续签结果 `state` 为 `renewed`（仍有可办场次）或 `review-renewal`（旧单场次全部不可办，附 `handoff`），并携带当前 `release`/`live_release`、旧回执坐标 `old_request_id`/`old_receipt`/`old_release`、逐场次 `lines` 判定，以及：

- `still_servable`（同义 `legacy_sessions`、`carry_forward_sessions`）：旧单还能办的场次键，只有 `carry-forward` 场次列入；
- `lines[].disposition`：`carry-forward`（当前行与截止时间未漂移且报名窗口、规则时限、容量均可用，旧指引继续有效）、`reissued`（截止时间或行版本已改但仍可报名，仅该条生成新指引）、`expired`（窗口/规则时限关闭或新截止已过）、`withdrawn`（撤回/永久撤销）、`unavailable`（容量或脏数据等），每条带机器可读 `reasons`，脏行逐条掩码不影响其他场次；
- `carry_forward` 与 `legacy_booking_by_presenter`：沿用的旧指引原文（`course`/`booking_until`/`seats`，居民已持有，不要求重领）；
- `reissued`、`reissued_sessions` 与 `booking_by_presenter`：只包含需要换发的场次的新指引，形状与首屏 `booking_by_presenter` 一致；不做整单换发，也不把整张旧单无条件背书为有效；
- `invalid`/`invalid_sessions`/`expired_sessions` 与 `counts`、`reasons`、`notes`、`receipt`（24 位摘要，算法同首屏回执）。

## 发布与查询状态

持久化采用SQLite WAL 增量链和逐记录倒排变更。`base` 控制预期版本，`operation_id` 使写入可重试。`upsert` 写入完整行，`remove` 从目录中撤下，`ban` 是不可由回滚恢复的撤销。`settings` 是合并进版本配置的完整顶层字段集合。普通有效窗口统一使用左闭右开区间。`POST /api/rollbacks` 需要 `base`、`to` 与 `operation_id`，回滚生成新版本。

`GET /healthz` 返回就绪状态和版本。`GET /routes` 返回已启用接口。读取请求须用 `application/json`，变更通过环境变量配置的操作员凭据授权。成功为 200，校验错误包含 `error` 与 `message`，过期游标和状态冲突为 409。
