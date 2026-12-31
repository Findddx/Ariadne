# 飞书机器人 · 本人与 Ariadne 的事项群

核对日期为 2026-12-31（UTC）。[适配器](../ariadne/feishu.py)实现了真实的飞书命令行调用，默认关闭。开发时只查看了本机命令帮助、参数结构和一手资料，使用[模拟测试](../tests/test_feishu.py)检查本地行为。**没有登录、读取真实群、建群或发消息，尚未确认具体租户可用。**

## 能做什么

每个事项有一个独立群号。群里应只有你和当前应用机器人，你是群主。机器人可将已经过上层授权的纯文本进度发到这个群。群名形如 `Ariadne · aa11bb22`，尾部取自建群操作的随机编号。项目名、事项标题、发起人和本地事项编号都不进群名。短编号便于辨认，不能用来认证、查找或绑定群。

这部分只处理出站通知，没有订阅你的私聊、监听所有群、以你的身份回复他人或将群内文字视为审批。给值班人或客户发消息需要独立的渠道与权限设计。项目与事项的对应关系、是否允许发出某条通知及如何恢复异常，由[项目逻辑](../ariadne/core.py)和[待办发送记录](../ariadne/hooks.py)管理。切勿让外部请求人或模型选择群号、本人标识、应用或可执行文件。

## 启用之前

1. 用专门的企业自建应用，开通机器人能力并发布。将应用可用范围和可见范围限制到需要使用的人，首先只纳入本人。关闭不需要的外部共享。确认你的账号和机器人属于同一企业，互相可见。不要用个人登录补足机器人权限。
2. 预先在受信任的机器上配置独立的飞书 CLI 配置名。应用密钥由本机受信任的凭据机制保管。Ariadne 不请求你把密钥、令牌、登录链接或二维码写进项目。配置中 `owner` 要用这一个应用下对应本人的 `ou_…`，`feishu.app_id` 为 `cli_…`，`feishu.profile` 为已配置的名称。同一人在不同应用下的 Open ID 不通用，参见[飞书标识说明](https://open.feishu.cn/document/server-docs/im-v1/message/create.md)。
3. 按下表核对应用权限。它们是本实现所选的窄范围组合。只开新的必要权限，平台上的权限生效条件仍以当前租户发布配置为准。

| 用途 | 首选应用权限 | 核对材料 |
| --- | --- | --- |
| 以机器人名义建群 | `im:chat:create` | [创建群](https://open.feishu.cn/document/server-docs/group/chat/create.md) |
| 查询群属性 | `im:chat:read` | [获取群信息](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/chat/get.md) |
| 查看成员、确认调用者在群 | `im:chat.members:read` | [成员列表](https://open.feishu.cn/document/server-docs/group/chat-member/get.md)、[机器人在群检查](https://open.feishu.cn/document/server-docs/group/chat-member/is_in_chat.md)、[CLI 分列人员和机器人](https://github.com/larksuite/cli/blob/v1.0.85/skills/lark-im/references/lark-im-chat-members-list.md) |
| 以应用名义发送文本 | `im:message:send_as_bot` | [发送消息](https://open.feishu.cn/document/server-docs/im-v1/message/create.md) |

本机核对版本为 `lark-cli 1.0.85`，Context7 检索到相邻版本 1.0.86，具体字段以本机参数结构和 1.0.85 上游实现为准。程序要求可直接执行的原生 `lark-cli.exe`（Windows）或 `lark-cli`。可指定可信绝对路径，未指定时检查系统搜索路径及其下的 `node_modules/@larksuite/cli/bin`。不运行批处理、PowerShell 包装脚本或动态拼接的命令。进程环境只传必要的本地目录、系统及语言设置，依赖自定义环境变量、企业代理或外部凭据程序的配置需单独验证。

## 调用和核验顺序

以下是传输层接口，正式任务应交给发送队列。直接调用接口不会替你登记项目权限、接收授权撤销或保存操作记录。

| 接口 | 约束及结果 |
| --- | --- |
| `Feishu(owner_open_id, profile=..., app_id=..., enabled=True)` | 仅显式开启后才允许调用。正式配置应固定应用 ID。构造本身不联网。单个命令默认超时 15 秒，一次业务动作包含多条命令 |
| `ensure_chat(case_id, title, request_id)` | 仅用于本地确认尚无会话的事项。创建一个内部私有普通群，要求入群审批，群信息仅群主和管理员可编辑。邀请名单只有本人，建群机器人自动加入。建群后立即核查，成功返回 `oc_…` |
| `verify_chat(chat_id)` | 核验通过返回真。群属性、成员或在群状态不能证明符合要求时返回假。调用中断、身份错误或响应无法解析时抛出 `FeishuError`，同样不能继续 |
| `send_owner(chat_id, text, request_id)` | 每次独立重新核查，正文以标准输入传递，不出现在命令行参数中。只发送纯文本，不解析 Markdown 附件。核对响应中的群号、发送方类型和应用 ID 后返回消息号 `om_…`。这只能证明拿到了平台回执，不能证明人已阅读 |
| `ensure_chat_checked(..., ready=...)` 和 `send_owner_checked(..., ready=...)` | 供发送队列使用。远端读取核验之后、真正写入之前再调用上层检查函数。只有明确返回布尔真才继续 |

**每次核验都要一起满足以下条件。**

1. 使用指定配置和 `--as bot`。[命令行身份诊断](https://github.com/larksuite/cli/blob/v1.0.85/cmd/whoami/whoami.go)必须表明指定配置下的飞书应用机器人可用。建群前也先执行此检查。普通请求必须返回成功的机器人身份响应，参见[命令行响应结构](https://github.com/larksuite/cli/blob/v1.0.85/internal/output/envelope_success.go)。
2. 群状态正常，类型为普通私有群，外部群标记明确为假，入群需审批。群主的 Open ID 对应本人，人数和机器人数各为一。
3. [普通成员接口会过滤机器人](https://open.feishu.cn/document/server-docs/group/chat-member/get.md)。因此另用 [`+chat-members-list`](https://github.com/larksuite/cli/blob/v1.0.85/shortcuts/im/im_chat_members_list.go) 核对两份名单和各自总数。唯一人员必须是本人，唯一机器人的应用 ID 必须与当前配置一致。名单被截断、有后续页面或缺失所需字段均不发。
4. 通过[是否在群接口](https://open.feishu.cn/document/server-docs/group/chat-member/is_in_chat.md)确认当前调用的机器人确实在目标群里。既往核验记录不可代替本次检查。

没有独立的 `im messages create` 命令可同时满足本机版本与标准输入要求。发送使用 CLI 的固定 `POST /open-apis/im/v1/messages`，目标类型固定为群。检查机器人是否在群也使用固定接口。对外没有通用执行命令、任意网址或任意收件人接口。

## 超时、去重与剩余风险

建群和发消息分别使用预先持久保存的随机操作编号（小写 UUIDv4）。[建群](https://open.feishu.cn/document/server-docs/group/chat/create.md)对相同编号及群主的去重窗口为 **10 小时**，[发送消息](https://open.feishu.cn/document/server-docs/im-v1/message/create.md)对相同编号的窗口为 **1 小时**。不能依靠群名或这些有限窗口保证永久唯一，不能换新编号试到成功。复制数据库后同时运行两套独立发送端也可能破坏本地记录的一致性。

| 情况 | 应对 |
| --- | --- |
| 核验不通过、提交前权限撤销 | 确认本次写入尚未发起时抛出 `FeishuNotSent`。暂停，查明身份、成员、授权或配置后再人工处理 |
| 命令执行后超时、进程退出、平台返回异常、建群后复验失败 | 可能已经在飞书产生影响。保存原操作记录，人工核对群号、机器人和实际消息，确定没有发生后才考虑重新提交 |
| 新增成员、机器人或群属性变化 | 停止发新消息。已有历史是否暴露需单独核对，撤销授权不会自动撤回已发内容 |

飞书核验、项目授权与远端写入分属不同请求。最后一次核验到平台实际执行之间，成员和授权仍可能变化。群主可改变设置，组织保留与审计规则也可能适用。这里没有端到端保密承诺。通知应只含最少必要信息，不得包含密钥、凭据、未经许可的原文或其他项目数据。适配器不会自行判断正文是否含敏感内容。

## 怎样验收

在项目根目录运行 `python -B -m unittest discover -s tests -p "test_feishu.py" -v`。测试拦截全部命令执行，用虚构回执检查身份、群属性、非完整成员名单、撤销、重复操作风险和异常信息。无需账号或网络。

真实验收需要本人明确授权后，使用单独的测试应用和无敏感内容的虚构事项。先核实群中只有测试者与应用，再发送一条预先同意的固定文本，核对实际发送身份和回执。修改群的入群审批要求后应停止发送。若租户不支持单人加机器人建群、无法返回完整名单或 CLI 版本改变响应结构，应保持关闭并分析原因，不放宽检查，也不改用个人账号。
