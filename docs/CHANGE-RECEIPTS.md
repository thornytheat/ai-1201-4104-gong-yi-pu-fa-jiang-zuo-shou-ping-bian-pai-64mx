# 公益普法讲座首屏编排变更回执

`sample_data/request.json` 是完整查询实例。`sample_data/field_catalog.json` 包含初始目录和演练变更。选择任一已记录的行更正，会在后续回执里看到该行的新版本。

运维需要对比 `course_slot` 数据时，先查看 `release`、`live_release` 和记录的 `row_version`，再检查观察证据的 `rules_revision`。目录回滚可以恢复正常旧索引，永久撤回保持生效。

## 旧回执续签对账

`POST /api/receipts/renew`（CLI：`python3 -m civic_talks renew <请求>`）引用本人领取过的旧回执，按当前发布版逐场次对账。续签结果的 `lines` 保留每个旧条目的 `old.row_version`/`old.booking_until` 与当前行的 `current.row_version`/`registration_closes`；`still_servable` 列出旧单仍可办理的场次，`reissued` 只给出截止时间漂移且仍可报名场次的新指引。续签记录在 `receipt_renewals` 表按 `renewal_id` 幂等，重试跨发布版也返回同一份新回执；旧回执仍保存在 `issued` 中不被改写。演练样例见 `sample_data/renewal.json`、`sample_data/deadline_change.json` 与 README“旧回执续签”。
