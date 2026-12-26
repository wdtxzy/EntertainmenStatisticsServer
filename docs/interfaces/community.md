# 社区接口 v1

## 给客户端的契约

- 前缀 `/v1/community`。全部请求带已有 App 登录会话。普通账号和 Emby 登录均可，游客或过期会话 401，仅 PRD 统计会话 403。用 `GET /me` 取开关、昵称、规则和管理员身份。首页仍允许匿名。
- 原生客户端所有写请求带 `X-Community-Client: 1`，有请求体时用 `Content-Type: application/json`，无体操作不发送正文。同源网页可用同源 Origin 替代自定义头，跨源写即使有头也拒绝。含分块请求在内最多 32768 字节。所有响应 `Cache-Control: private, no-store`。切换账号或服务地址清列表、草稿引用与游标，不记录正文或举报内容。
- 成功默认 200，创建帖子和评论为 201。时间均为 Unix 秒，ID、版本、计数均为整数。请求的未知字段一律拒绝。纯文本先把 CRLF 换成 LF、NFC 规范化并去首尾空白，长度按 Unicode 码点计，不接受空白、纯不可见、非法控制字符。按纯文本展示，不自动把链接变成可点击内容。
- 所有分页请求接受 `limit`（1–50，默认 20）和 `cursor`（首屏省略），返回 `{"items":[],"next_cursor":null}`。将非空游标当不透明字符串 URL 编码后原样传回，筛选、排序、用户变化时重置。帖子、评论和我的帖子按新 ID 倒序，举报和操作按记录 ID 倒序。没有多级回复。
- 先发后审。发帖、评论前必须先展示规则并经用户主动同意版本 1。禁止违法、骚扰、泄露隐私、广告引流、侵权、刷屏和未成年人伤害。用户可举报、屏蔽或申诉。仅本人能改帖、删自己的帖或评论。管理操作不替代用户删除。
- 社区与豆瓣完全独立。不得提交豆瓣账号信息、表单、私有图片或同步开关。客户端的同时发到豆瓣默认关，服务端只保存这次明确发到社区的内容。

### 账号和内容

| 方法与路径 | 请求 | 成功结果 |
| --- | --- | --- |
| GET /me | 无 | author、is_admin、terms_version、accepted、muted_until（可空）、write_enabled |
| PUT /me/terms | `{"version":1}` | 同 /me，重复同意安全 |
| POST /posts | 下方帖子输入 | 新帖子 |
| GET /posts | kind 可选，sort 为 latest（默认）或 hot，分页 | 帖子页 |
| GET /me/posts | 分页 | 自己未删除的帖子页，包含隐藏和已下架 |
| GET /posts/{id} | 无 | 可见帖子 |
| PATCH /posts/{id} | 完整帖子输入加当前 version，省略选填字段会清空 | 修改后的帖子，版本加一 |
| DELETE /posts/{id} | 无 | deleted 为清除行数，含本帖下的一级评论 |
| POST /posts/{id}/comments | `{"body":"我也喜欢这一段"}`，1–500 | 新评论 |
| GET /posts/{id}/comments | 分页 | 可见评论页 |
| DELETE /comments/{id} | 无 | `{"deleted":1}` |
| PUT 或 DELETE /posts/{id}/like | 无 | like_count、liked |
| PUT 或 DELETE /comments/{id}/like | 无 | like_count、liked |
| DELETE /me/content | 无，客户端二次确认 | deleted 为清除的内容行数，重复执行可为 0 |

帖子输入示例：

```json
{
  "kind": "film",
  "title": "值得重看",
  "body": "这次注意到了背景里的细节。",
  "rating": 5,
  "item": {"kind":"film","title":"影片名","subtitle":"1994","external_id":"1292052"}
}
```

- kind 为 film（电影或剧集）、music、book、thought。前三类必须有同类型 item，心得可省略或带任一类型卡片。title 可空、最多 60，body 必填 1–2000。rating 仅有关联条目时可选，整数 1–5，空值表示未评。
- item.kind 为 film、music 或 book，item.title 1–160，subtitle 可空、最多 120，音乐只带曲名和歌手或专辑文字，书籍只带书名和作者文字。external_id 仅允许影视的豆瓣 ID（1–18 位正整数字符串，可省略）。不能传封面字段。服务端只从既有首页目录校正匹配标题，并在符合公开豆瓣图片路径白名单时附加 cover_url。缺省用占位。切勿传音乐私有键、书架链接、原始播放或阅读记录。
- 帖子响应字段为 id、parent_id（null）、kind、title、body、rating、item、state、version、created_at、updated_at、author、is_mine、like_count、liked、comment_count。可空字段可以是 null，item.cover_url 可缺省。author 仅含 id（内部账号 ID）和 nickname（排行榜昵称，无可用昵称时为「影友」）。禁止用昵称判断归属。评论结构相同，kind 为 comment，parent_id 为帖子 ID，title、rating、item 为 null，不含 comment_count。
- 点赞 PUT 和取消 DELETE 都幂等，按返回值刷新。comment_count 只计本人可见的评论，like_count 为全体点赞总数。帖子不可见时也不能读取、点赞或新增其评论。帖子删除会清除整条讨论，包括其他人的回复，删除前须提示。作者仍可从已知 ID 删除自己在隐藏帖子下的评论。
- hot 按点赞数降序，再按 ID 降序，首屏冻结排序 600 秒。每个账号、每种筛选仅保留一份顺序，刷新首屏后旧游标失效，返回 409 时重载。后续翻页实时过滤屏蔽、删除、隐藏和变更类型的条目。latest 用 ID 游标，不因编辑或新发帖重复翻页。
- 创建失败或超时不要盲目重发，先刷新本人帖子或评论页。相同账号 24 小时内全站帖子、同一帖子下的评论分开以归一化正文判重，忽略大小写、空白与不可见字符，删除后解除判重。正文编辑排除当前帖。

### 举报、屏蔽和管理员

| 方法与路径 | 请求 | 成功结果 |
| --- | --- | --- |
| POST /reports | target_type 为 post、comment 或 user，target_id，reason 为 spam、abuse、privacy、illegal、copyright 或 other，detail 可选 1–300 | id 为举报编号，同一用户同目标同版本未结案时去重 |
| POST /appeals | reason 为 1–300 字说明 | id 为申诉编号，已有未结案申诉时返回原编号 |
| PUT 或 DELETE /blocks/{id} | 目标用户 ID，无正文 | blocked 布尔值 |
| GET /blocks | 无 | items 为已屏蔽的 author 数组 |
| GET /admin/reports | 分页 | 未结举报与申诉页 |
| GET /admin/actions | 分页 | 处理记录页 |
| GET /admin/content/{id} | 帖子和评论共用内容 ID | 管理员复查，包括隐藏与下架，不含已删除 |
| POST /admin/content/{id} | action 为 hide、remove、restore、dismiss，当前内容 version，reason 1–300 | state、version |
| POST /admin/reports/{id}/resolve | 仅 user 或 appeal，reason 1–300 | resolved 为 true |
| PUT /admin/users/{id}/mute | seconds 为 60–31536000，reason 1–300 | muted_until，重新设置从现在起算 |
| DELETE /admin/users/{id}/mute | JSON 正文 reason 1–300 | muted_until 为 null |

不可举报或屏蔽本人。单向屏蔽在列表、详情、评论、评论数和互动入口生效，不会让被屏蔽者自动屏蔽自己。禁言期间不能新发帖、编辑或评论，仍能删除、举报和申诉，期限到后自动恢复。用户举报不会触发自动封号。

管理员接口由服务端校验，非管理员 403。举报项包含 id、account_id（提交者）、target_type、target_id、version（举报时的版本）、reason、detail、created_at、closed_at 和最新 content 或 author。申诉类型为 appeal。处理时使用最新 content.version，注意编辑后原举报版本与内容可能不同。处理记录含 id、account_id（操作人，自动隐藏为 null）、target_type、target_id、action、reason、created_at，resolve 对应 report ID，mute/unmute 对应 user ID。管理员原因写处置依据，不复制原文或私人信息。

| 状态 | 普通读者 | 转换 |
| --- | --- | --- |
| visible | 可见 | 新建即时展示，首个未结举报进入 reported |
| reported | 可见 | 不同举报人达阈值自动 hidden。编辑会重新检测并保留未结举报，跨版本同一举报人只计一次。dismiss 驳回举报并恢复 visible |
| hidden | 不可见 | 自动临时隐藏或管理员 hide，保留未结队列。管理员 restore 恢复，remove 下架 |
| removed | 不可见 | 管理员下架，仍可由管理员 restore |
| deleted | 不可见 | 作者删除或整帖清除，不能恢复 |

管理员可直接隐藏、下架或恢复任一未删除内容。管理处置和编辑递增版本，举报本身不改正文版本。restore、remove、dismiss 关闭对应内容全部未结举报。作者不能编辑已隐藏或下架内容。用户举报与申诉由管理员按需先调整禁言，再单独 resolve。

### 限流与错误

按内部账号在 SQLite 持久化，固定窗口按北京时间整分、整点、零点切换。读共 90 次/分钟，写共 60 次/分钟。另限成功发帖 2 次/分钟、10 次/天，评论 5 次/分钟、50 次/天，编辑 20 次/小时，举报与申诉合计 10 次/小时。基础词表在 `community_policy.py`，额外词表通过配置追加。提交和编辑检查标题、正文、卡片文字，拦截联系方式、常见网址、标签和敏感词。规则只能降低风险，需结合举报复查。

错误体为 detail 字符串或框架参数校验数组（type、loc、msg）。客户端优先按状态码处理。

| HTTP | detail 或处理 |
| --- | --- |
| 401 | 缺失、无效或过期登录，提示重新登录 |
| 403 | 仅统计身份、跨源写、client_header_required、admin_required、terms_required、muted、moderated |
| 404 | not_found，目标不存在、不可见、非本人修改或父帖不可见 |
| 409 | version_conflict 刷新后确认，duplicate_content 检查已发表内容，cursor_expired 重新加载，invalid_transition 重新核对状态 |
| 413 / 415 | body_too_large / json_required |
| 422 | content_rejected、invalid_cursor、self_target 或字段校验错误 |
| 429 | rate_limited，遵循 Retry-After 秒数 |
| 503 | community_disabled 隐藏入口，read_only 停止发布，数据库忙按 Retry-After 重试读取 |

## 配置和上线

环境变量由 Compose 传入，修改后在下次创建应用时生效。两个开关出厂均关闭。

| 变量 | 默认 | 行为 |
| --- | --- | --- |
| ACTIVITY_COMMUNITY_READ | 0 | 1 开启社区，0 时所有社区接口停用 |
| ACTIVITY_COMMUNITY_WRITE | 0 | 读已开时设 1 才能发布、编辑、点赞和同意规则。仅关写时保留删除、清除、取消点赞、举报、申诉、屏蔽和管理员处置 |
| ACTIVITY_COMMUNITY_ADMIN_ACCOUNT_IDS | 空 | 逗号分隔的内部正整数账号 ID，首期负责人由部署方设置为 1。不会从昵称或客户端标志推断管理员 |
| ACTIVITY_COMMUNITY_REPORT_THRESHOLD | 3 | 同一内容未结的不同举报人数，正整数，仅触发临时隐藏 |
| ACTIVITY_COMMUNITY_BLOCKED_WORDS | 空 | 逗号分隔追加拦截词，不覆盖基础词表 |

上线前先完成备份和授权管理员配置，开读检查 /me 与审核队列，再开写。指定负责人和替补，定期检查未结举报和申诉。紧急关写不影响删除与治理。暂不提供图片、收藏、外链、私信、通知或豆瓣发布接口。

## 数据生命周期与恢复

- 解绑音乐、书架等来源和退出登录都不删除已发布内容。现有服务没有统一的账号注销路由。注销流程应在撤销会话前调用 DELETE /me/content 并确认成功。此接口删除本人帖子、评论、点赞、发起的屏蔽、同意记录和热榜缓存，清空本人举报说明。保留他人屏蔽、禁令、限流、必要审核记录和无原文的删除标记。不删除 App 账号，不影响豆瓣。
- 社区内容按一张表存帖子和评论。删除在同一事务清空标题、正文、评分和卡片，删除相关点赞，关闭并清理举报说明。community_deletions 只留序号、内容 ID、删除时间。部署脚本检查内容、删除事件和审核记录数量不减少，允许点赞、屏蔽等可撤回数据减少。账号合并沿用 merge_accounts 的预演与复核，迁移两侧引用，去掉重复关系和自屏蔽，同一限流窗口合计、禁言取较晚期限。合并管理员账号时另行调整配置。
- 部署前备份仍由 scripts/deploy.sh 完成。上线时另由运维在受控调度器配置每日 SQLite 在线快照，每次备份前后及重要删除、审核或账号合并后更新独立恢复清单。清单包含库标识、合并关系、内容状态与版本、删除事件、禁言、屏蔽等必要 ID，不含帖子正文。两者写入不同的加密受限存储，异机保管，按天轮换 30 天，最新清单保留至其覆盖的最后一份备份过期。工具仅生成权限 0600 的文件，**自身不提供加密、异机上传、定时或轮换**。需配合部署方的加密卷、备份系统和密钥恢复流程使用。不得把快照、清单或日志放进仓库。
- 以下为运维命令示例，目标路径每次须全新，恢复只能在隔离目录对副本操作。

```sh
python -m activity_service.community_backup "$DB" "$DAILY_COPY"
python -m activity_service.community_backup "$DB" "$SAFETY_COPY" --ledger-only
python -m activity_service.community_backup "$DAILY_COPY" "$RECOVERY_COPY" --replay "$SAFETY_COPY"
```

- 灾难恢复先关读写，取同库最新可信清单，确认备份与清单时间和完整性，缺失期间的删除、处置和合并需人工核对。恢复命令拒绝库标识不符、合并历史不符或可识别的过旧版本，不能代替时间核对。重放删除，保留较严禁言、屏蔽和下架，清理取消的赞以及失效的同意，旧编辑版本与被举报内容保守隐藏待复核。清单不恢复新帖子、正文或完整审核队列。核对隐藏项、未结投诉、账号映射、完整性、外键、删除样本和授权，再允许读写。定期在离线副本演练，自动用例见 tests/test_community.py。
