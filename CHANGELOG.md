# 更新日志

## 0.2.3-unstable

- 修复跨机器人隔离的两处越界（行为修正：现有配置的可见范围可能收窄，升级前请确认）
  - `out_of_group_mode=bot` 不再跨机器人：即使开启 `cross_bot_share`，`bot` 模式也只与本机器人的组外会话共享。此前会串到其他机器人的组外会话，与本模式「同机器人」的定义不符
  - `out_of_group_mode=global` 不再绕过 `cross_bot_share`：未开启该开关时，跨机器人共享在代码层面被禁止，`global` 退化为 `bot`。此前 `global` 可绕过开关，与「关闭时不同机器人之间永不共享」的承诺冲突
  - 现在 `cross_bot_share` 是跨机器人的**唯一入口**：显式分组的会话，或 `global` 模式下的组外会话
  - 初始化时若 `out_of_group_mode=global` 但 `cross_bot_share` 关闭，会输出一条警告说明已退化为 `bot`
- 文档同步：README 与配置 Schema 明确 `bot` 仅限本机器人、`global` 需配合 `cross_bot_share`
- 性能优化：共享组配置改为按配置签名记忆化解析，并缓存每会话的判定结果
  - 此前 `share_groups` 在每个 LLM 请求中会被重复 `json.loads`（每条池记录一次），开销随组配置规模线性增长
  - 实测组外会话（600 条组条目）：单次请求 3.76 ms → 0.03 ms；10 次请求的 JSON 解析次数 500 → 1
  - 配置变更时签名变化会自动失效缓存，无需重启
- 性能优化：消息池落盘改为 3 秒窗口合并写入（`terminate()` 时立即 flush）
  - 此前每条消息都要重写整个快照（1 机器人约 13 KiB、5 机器人约 67 KiB）并触发一次 `deepcopy`
  - 现在一簇消息合并为一次写入；写失败时保留待写状态，由下一条消息或重载时重试，不会空转重试
  - 代价：进程被强杀时最多丢失最近 3 秒的流水；正常重载不丢
- 修复：增量注入中因预算被裁剪的记录不再永久丢失。此前 `_last_seen` 会直接推进到最新序号，被裁掉的记录下一轮判定为「已见过」而永不注入，日志却声称「pending for next request」。现在这些记录记入 owed 集合，下一轮优先补投，日志改为如实的 `deferred`
- 修复：`max_chars` 现在约束整个注入块。此前只统计记录行，固定的说明头尾（约 363 字符）与换行不计入，实际注入量比配置值高约 14%；默认值相应从 3000 调整为 2000
- 修复：`/` 开头的指令消息在构建消息链**之前**就被跳过。此前先构建链再判断，`file_component_mode` 为 `caption`/`full` 时会为指令消息里的图片白跑一次转述 LLM 调用
- 安全：记录中的块分隔符（`<system_reminder>`、`--- BEGIN/END CONTEXT ---`）在注入时被中和，用户无法通过输入 `</system_reminder>` 提前闭合共享块、把内容伪装成系统指令
- 新增 `include_sender_id`（默认关闭）：开启后在昵称后附加发送者 ID（`小明#10001`），用于区分昵称相同的不同用户
- 会话注入状态改为 LRU（上限 2048 个会话），不再随会话数量单向增长
- 文件读取改为在线程中执行，不再阻塞事件循环；日志改为惰性格式化，避免关闭 DEBUG 时仍构造字符串
- 工程化：新增 39 项 pytest 单元测试、`pyproject.toml`（ruff 配置）与 GitHub Actions CI

## 未发布

- 新增**缓存优化**（激进模式，默认关闭，`enable_cache_optimization`）：修复开启共享后服务端前缀缓存命中率大幅下降的问题
  - `incremental_injection`：增量注入，会话首次请求注入全量，之后只注入新增记录 + 最近 `keep_recent` 条保底
  - `cache_ratio`：注入块大小受可缓存上下文体积比约束，保证命中率下限
  - `include_timestamps`：可单独关闭记录行时间戳，进一步压缩注入量
- 消息记录增加自增序号（`seq`），增量注入依赖其判定新增；老数据无 `seq` 时按全量注入处理，无需迁移

## 0.2.1

- 新增 `file_component_mode`：消息中非文本组件（图片/文件/语音等）的处理方式（ignore / placeholder / caption / full）
- `caption` 与 `full` 模式支持图片 AI 转述：`caption_prompt`（与 AstrBot 内置一致）、`caption_use_multimodal` 多模转述开关、`caption_text_provider_id`（纯文本转述模型，始终启用）、`caption_multimodal_provider_id`（多模态转述模型，仅转述图片内容）；提供商选择使用 WebUI 选择器
- `full` 模式：文件读取文本内容转发（`max_file_chars` 独立上限，默认 2000），图片同样转述，整行不再受单条消息截断限制
- 所有文件转述设置归入「文件与图片转述」设置组
- 更新描述：跨机器人共享为可选项而非禁止

## 0.2.0

- 新增**跨机器人共享**（`cross_bot_share`，默认关闭，开启后仅显式分组的会话互通）
- 新增 `out_of_group_mode`：组外会话的处理方式（isolate 完全独立 / bot 同机器人组外互见 / global 全机器组外互见，组内只见组内、组外只见组外，互不可见）
- 组条目支持通配符：`*`（本机器人全部会话）、`bot:*`（指定机器人全部会话）
- `share_groups` 改为 JSON 编辑器（键为组名、值为 umo 数组），兼容旧格式
- 完善 debug 日志：记录/会话命中/各池贡献条数可观测
- 规避 AstrBot `check_config_integrity` 清空 dict 类型配置内容的缺陷（改用 text 存储）

## 0.1.1

- 新增插件 Logo（`logo.png`）
- README 补充：本插件不修改任何会话的上下文

## 0.1.0

- 首个版本：同一机器人的不同会话共享 LLM 上下文
- 支持多共享组、时间窗与长度上限
- 跨机器人（self_id）上下文永不共享
- 消息流水 KV 持久化，重载不丢失
