> [!NOTE]
> 本插件没有发布至插件市场，仅为自用

# Shared Context · 共享上下文

![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)
![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.9.2-blue)
![Python](https://img.shields.io/badge/python-%3E%3D3.10-blue)
![Version](https://img.shields.io/github/v/tag/Galaxy1108/astrbot_plugin_shared_context)
![GitHub stars](https://img.shields.io/github/stars/Galaxy1108/astrbot_plugin_shared_context)

> [!IMPORTANT]
> 本项目代码完全由 AI 生成

## 这是什么

让同一台 AstrBot 上的不同会话能互相感知对方的聊天内容。

例子：A 私聊机器人说"我去吃饭了"，之后 B 私聊机器人时，AI 知道"A 去吃饭了"，但不会告诉 B 这件事是谁说的。

- 同一个机器人下的会话：默认互通
- 不同机器人之间：默认隔离，需要手动配置才会打通

## 它不会做什么

插件**不修改**任何会话本身：

- 不写入会话历史
- 不修改 `system_prompt`
- 不影响 `/reset` 和"隔离会话"功能

它只在每次请求模型时，临时把其他会话的近期消息附在请求末尾，请求结束就丢弃。

## 工作原理

1. **记录**：插件记下每个机器人下所有会话的消息，包括用户消息和（可选）机器人回复
2. **注入**：模型回复前，把**其他会话**最近的消息作为一段临时上下文附上
3. **排除**：当前会话自己的消息不会重复附上

## 主要特性

| 特性 | 说明 |
| --- | --- |
| 开箱即用 | 装好就生效，同一机器人下的会话自动互通 |
| 分组共享 | 可以划分多个组，只有同组的会话互通 |
| 跨机器人隔离 | 不同机器人的消息分开存放，除非显式开启并分组 |
| 大小有上限 | 消息条数、每轮注入字符数、单条长度、时间窗口都可以限制 |
| 持久化 | 消息保存在 AstrBot 的 KV 存储中，重载或重启插件不丢失 |
| 防注入 | 消息中的 `</system_reminder>` 等分隔标记会被替换，无法借此伪装成系统指令 |

**持久化的一个细节**：写入每 3 秒合并一次。正常重载插件时会立即落盘；但如果进程被强行杀掉，最多丢失最近 3 秒的消息。

## 安装

方式一：在 AstrBot WebUI 的插件市场搜索 `shared_context` 安装。

方式二：手动克隆到插件目录：

```bash
cd AstrBot/data/plugins
git clone https://github.com/Galaxy1108/astrbot_plugin_shared_context
```

安装后，在 WebUI 的插件管理里点击"重载插件"。

**要求**：AstrBot 4.9.2 或更高版本。

## 快速上手

只想看看效果、不做任何分组的话，什么都不用改，装好即可。默认行为：同一个机器人下的所有会话互通。

需要分组、跨机器人共享等进阶用法，请看下面的配置说明。

## 配置项

所有配置都在 WebUI 的插件设置里修改，保存后重载插件即可生效。

### 1. 共享组

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `enable_custom_groups` | `false` | 开启后才会按组划分共享范围。关闭时，同一机器人下的所有会话都互通 |
| `share_groups` | `{}` | 分组的具体内容，见下文[共享组怎么写](#共享组怎么写) |
| `out_of_group_mode` | `isolate` | 不在任何组里的会话如何处理（见下表） |
| `cross_bot_share` | `false` | 跨机器人共享的总开关，见[跨机器人共享](#跨机器人共享) |

`out_of_group_mode` 的三个取值：

| 取值 | 含义 |
| --- | --- |
| `isolate`（默认） | 组外会话完全独立，不记录、不接收别人的消息 |
| `bot` | 组外会话与本机器人的其他组外会话互通，不跨机器人 |
| `global` | 组外会话与所有机器人的组外会话互通。**必须同时开启 `cross_bot_share`**，否则等同于 `bot`。不推荐 |

### 2. 上下文大小

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `max_messages` | `50` | 消息池最多保留的消息条数 |
| `max_tokens` | `800` | **主要的注入量限制**。按 token 计，中英文的实际字数不同：中文约 1 token/字，英文约 0.27 token/字符 |
| `max_chars` | `2000` | 字符数硬上限，作为兜底。与 `max_tokens` 同时生效，谁先达到谁生效。包含固定说明文字约 360 字符 |
| `max_message_chars` | `200` | 单条消息超过此长度会被截断 |
| `time_window_minutes` | `0` | 只注入最近 N 分钟内的消息。`0` 表示不限制 |

### 3. 消息内容

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `include_bot_replies` | `true` | 是否共享机器人自己的回复。回复中可能含隐私信息，介意的话关掉 |
| `skip_command` | `true` | 以 `/` 开头的指令不记录 |
| `include_timestamps` | `true` | 注入的每条消息是否带时间戳。关闭可以省一点 token |
| `include_sender_id` | `false` | 在昵称后附加发送者 ID（如 `小明#10001`），用于区分同名用户。默认关闭，避免向其他会话暴露用户 ID |

### 4. 缓存优化（默认关闭）

共享内容位于请求末尾且每轮都在变，因此它本身永远无法命中缓存 —— 这一项优化做的不是"提高命中率"，而是**减少每轮额外的 token 开销**。详见后文[缓存优化说明](#缓存优化说明)。

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `enable_cache_optimization` | `false` | 总开关 |
| `incremental_injection` | `true` | 第一次请求注入全部，之后只注入新增消息 |
| `inject_only_on_change` | `true` | 其他会话没有新消息时，本轮完全不注入。这是最省成本的一项 |
| `refresh_every` | `20` | 每 N 次注入后强制全量刷新一次，防止长会话逐渐失忆。`0` 表示关闭 |
| `keep_recent` | `3` | 有新增消息时，额外附带的最近消息条数，保证上下文衔接 |
| `cache_ratio` | `1.5` | 注入内容的 token 上限 = 可缓存上下文的 token 数 × 这个倍数。历史短时自动缩小 |

### 5. 图片与文件

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `file_component_mode` | `ignore` | 非文字内容的处理方式，见下表 |
| `caption_use_multimodal` | `true` | 开启：用多模态模型直接看图。关闭：用纯文本模型转述 |
| `caption_text_provider_id` | 空 | 纯文本转述模型。留空则用当前会话的模型 |
| `caption_multimodal_provider_id` | 空 | 多模态转述模型，仅在开启 `caption_use_multimodal` 时显示。留空则依次回退到纯文本模型、当前会话模型 |
| `caption_prompt` | `Please describe the image using Chinese.` | 看图用的提示词，与 AstrBot 内置保持一致 |

`file_component_mode` 的四个取值：

| 取值 | 图片 | 文本文件 | 语音、视频等其他 |
| --- | --- | --- | --- |
| `ignore`（默认） | 忽略 | 忽略 | 忽略 |
| `placeholder` | 记为 `[图片]` | 记为 `[文件: 文件名]` | 记为对应占位符 |
| `caption` | 调用模型生成一句描述 | 同 `placeholder` | 同 `placeholder` |
| `full` | 同 `caption` | 读取文件内容（最多 `max_file_chars` 字符） | 同 `placeholder` |

> 注意：每张图片转述都会额外调用一次模型，图多时费用会明显增加。模型不支持看图时，转述失败会退回到 `[图片]` 占位。

## 共享组怎么写

### 第一步：找到会话的 ID

在要查询的会话里发送 `/sid`，AstrBot 会返回该会话的 `unified_msg_origin`，格式为：

```
平台实例ID:消息类型:会话号
```

示例：

- `qq-bot:FriendMessage:10001`：QQ 私聊
- `qq-bot:GroupMessage:20002`：QQ 群聊

### 第二步：填写 `share_groups`

`share_groups` 是一段 JSON：键是组名，值是这个组包含的会话 ID 数组。编辑器会实时校验格式。

```json
{
  "工作群": ["qq-bot:GroupMessage:20002", "wechat-bot:GroupMessage:789"],
  "好友": ["qq-bot:FriendMessage:10001", "telegram-bot:FriendMessage:222"],
  "全家桶": ["*"],
  "整台机器人": ["qq-bot:*"]
}
```

### 数组中每个条目的三种写法

| 写法 | 含义 |
| --- | --- |
| `qq-bot:FriendMessage:10001` | 一个具体的会话 |
| `*` | 当前会话所属机器人的全部会话 |
| `qq-bot:*` | 指定机器人的全部会话 |

### 关于 `*` 的单向性

`*` 始终指**该会话自己所在的机器人**，不是所有机器人。

例：

```json
{ "组": ["*", "wechat-bot:FriendMessage:10001"] }
```

效果是：本机的会话能看到微信那个私聊，但微信那个私聊**看不到本机的会话**。这是单向的。

要双向互通，两边都要显式写出：

```json
{ "对称桥": ["*", "qq-bot:*", "wechat-bot:FriendMessage:10001"] }
```

### 分组的规则

- 组内会话之间互相可见，组外会话之间互相可见，两者互不可见
- 一个会话可以同时属于多个组，它能看到所有所属组成员的并集（不含它自己）
- 留空 `{}`，或关闭 `enable_custom_groups`，等同于同一机器人下的所有会话都互通

## 跨机器人共享

默认关闭，不同机器人之间完全隔离。

**开启步骤**：

1. 开启 `enable_custom_groups`
2. 开启 `cross_bot_share`
3. 把不同机器人的会话放进同一个组

```json
{
  "我的跨平台": ["qq-bot:FriendMessage:10001", "wechat-bot:FriendMessage:10001"]
}
```

**需要注意**：

- 只开组、不开 `cross_bot_share`，跨机器人的条目会被忽略
- `out_of_group_mode=global` 无法绕过 `cross_bot_share`
- 只有两个开关都开、并且显式分组，才会跨机器人互通。否则行为与旧版本完全一致

## 与群聊增强插件共存

- AstrBot 内置的群聊上下文感知，以及 [astrbot_plugin_astrbot_enhance_mode](https://github.com/Axi404/astrbot_plugin_astrbot_enhance_mode) 的群聊历史增强，负责的是**同一个群内**的上下文
- 本插件只注入**其他会话**的消息，同一会话的记录会被排除，因此不会重复注入
- 若同时使用 enhance_mode 的群聊历史增强，建议关闭 AstrBot 内置的群聊上下文感知，避免重复

## 注意事项

- **隐私**：共享的包括用户消息，以及（可选）机器人回复。机器人回复中可能含有用户隐私，介意的话关闭 `include_bot_replies`
- **图片和文件默认不记录**，需要时修改 `file_component_mode`
- **额外开销**：每轮请求都会携带共享内容，占用 token。想省就调小 `max_messages` 和 `max_tokens`
- **缓存优化的代价**：较早的消息不会每轮重复注入，跨多轮后的记忆会变淡。调小 `refresh_every` 或调大 `keep_recent` 可以缓解

## 缓存优化说明

DeepSeek、OpenAI 等服务有"前缀缓存"：请求开头的内容和上次相同时，可以便宜地复用。

共享内容位于请求**末尾**，而每轮用户消息都不同，缓存到那里就断掉了。所以这段内容**在结构上永远无法命中缓存**，与它自身是否稳定无关。优化的目标因此只能是：减少每轮不得不全价支付的 token 数量。

开启 `enable_cache_optimization` 后，从四个方面减少这部分开销：

1. **增量注入**：只注入上次之后新增的消息，不重复发送已经给过的内容
2. **静默期零注入**：其他会话没有新消息时，本轮完全不注入。其他会话安静多久，成本就是零多久
3. **周期刷新**：每 `refresh_every` 次注入强制全量补一次，解决增量模式"老消息永远不再出现"的问题
4. **自适应上限**：注入内容受 `cache_ratio` 约束，历史短时自动缩小

**实测对比**（400 轮对话，其他会话每 5 轮说一句，共 80 条消息，中文）：

| 策略 | 累计注入 token | 相对默认 |
| --- | --- | --- |
| 默认（每轮全量） | 276,205 | — |
| 静默零注入，不刷新 | 14,389 | 省 95% |
| 静默零注入 + 每 20 轮刷新 | 19,697 | 省 93% |
| 静默零注入 + 每 50 轮刷新 | 16,065 | 省 94% |

周期刷新只增加约 12%~37% 的开销，就能把"早先的共享上下文"补回来。

### 关于 `cache_ratio` 的命中率

注入块必定 miss，所以整体命中率 = 可缓存上下文 / (可缓存上下文 + 注入块)。由 `块 ≤ 上下文 × ratio` 可推出：

| `cache_ratio` | 命中率下限 |
| --- | --- |
| `1.5`（默认） | 40% |
| `1.0` | 50% |
| `0.67` | 60% |

想让命中率不低于 60%，把 `cache_ratio` 调到 `0.67` 左右。

## 常见问题

**两个机器人会串台吗？**
默认不会。消息按机器人分开存放。只有同时开启 `enable_custom_groups` 和 `cross_bot_share`，并显式分组后，才会跨机器人互通。`out_of_group_mode=global` 也无法绕过这一限制。

**群聊消息会被共享吗？**
会。群内消息（包括未 @ 机器人的闲聊）和机器人回复都会进入共享池。开启"隔离会话"的群里，群成员之间也能互相感知。

**修改配置后要重启吗？**
不需要。在 WebUI 保存后，重载插件即可生效。
