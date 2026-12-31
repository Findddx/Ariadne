# Ariadne

**一个在本机运行、按项目接受委托的工作分身原型。** 先约定要交什么、谁负责、哪些事可以直接做。之后 Ariadne 自己观察变化，整理进度，发现缺件时查找负责人，到期复查。对外承诺留给本人处理。

第一版围绕一件可验证的工作展开。假设某次交付要有 A 和 B 两份文件，只收到 A。即使上游工具说“运行成功”，Ariadne 仍会保留缺 B 的记录。补齐 B 后停止催办，内容是否合格由本人验收。

| 今天可以试什么 | 实际边界 |
| --- | --- |
| 在本机自动跟进 | 观察指定文件的大小和修改时间，生成草稿、清单和待办。停止程序后不会继续轮询，重启会接续到期工作 |
| 按项目和独立事件分开会话 | 可选真实飞书出站通道。每个项目及其独立事件各用一个本人和机器人的私有群。默认离线，尚未在真实租户联调 |
| 按人查协作历史 | 自动维护个人档案、项目职责、事项与事件链接。档案仅供本人阅读，不从通讯录批量收集 |
| 判断同事请求 | 在本地用虚构身份演练。支持范围内的草稿、清单会实际生成。回复同事、通知值班人和计算提交只记录模拟结果 |
| 重要事项由本人处理 | 常设授权、逐次决定、本人亲办和禁止动作分开处理。当前用明确规则进行判断，未接入大模型、真实收信服务或设备控制 |

## 五分钟运行一次

在项目根目录使用 Python 3.11 或更高版本，无需安装第三方包。以下命令只用虚构数据，不联网。首次初始化会在 `private/ariadne/` 中建立本地数据库和可阅读的档案。同一目录只初始化一次。

```sh
python -m ariadne init examples/start.json
python -m ariadne open atlas a17 "第十七次交付"
python -m ariadne progress a17 1 2
python -m ariadne show a17
```

你会看到最近数量为 1/2，拟交给 `lin`，还没有接手记录。打开 `private/ariadne/graph/index.md`，从“值班乙”进入工作项目，再打开交付核对、事项和历史。项目本身与 `a17` 有不同的会话编号。离线时只登记建群计划。

接着模拟一个需要你亲自处理的请求。`handled` 表示你在程序外已亲自处理。只有你确实履行了相应步骤，才应登记真实工作中的接手或验收。

```sh
python -m ariadne simulate a17 req1 alex promise
python -m ariadne show a17
python -m ariadne resolve req1 handled
python -m ariadne ack a17 lin
python -m ariadne progress a17 2 2
python -m ariadne accept a17
```

## 让它自己发现缺件

```sh
python -m ariadne open atlas a18 "第十八次交付"
python -m ariadne track a18 A.txt B.txt
python -m ariadne watch --seconds 3
```

`track` 会打印该事项专用的 `deliveries` 文件夹。把非空的 `A.txt` 放进去，等两轮检查，在另一个终端运行 `python -m ariadne show a18`。随后补入 `B.txt`，再检查状态。使用 Ctrl+C 停止。目录丢失、权限错误和不安全的链接会单独记录。程序不打开交付物，也无法判断其内容、质量或真实性。

首次配置参照 [start.json](examples/start.json)。用 `python -m ariadne --home private/other init private/settings.json` 建立另一套私密工作区。后续命令沿用同一个 `--home` 参数。真实身份和配置只能放在私密目录。演练配置不能用于真实发送。

## 从哪里继续

| 目标 | 入口 |
| --- | --- |
| 理解每一步会自动做什么、如何隔离、暂停、恢复 | [使用与维护手册](docs/operations.md) |
| 选择常设授权，理解哪些决定会交还本人 | [决策规则](docs/policy.md) · [规则源码](ariadne/policy.py) |
| 看人、项目、文件与历史的对应关系 | [档案与图谱](docs/graph.md) · [文件观察器](ariadne/observe.py) |
| 核对飞书权限、群成员与回执限制 | [飞书接入说明](docs/feishu.md) · [持久化发送队列](ariadne/hooks.py) |
| 离线讨论其他场景的授权边界 | [在本机浏览器打开的推演页](docs/design/rehearsal.html) · [24 道情境题](docs/design/cases.json)。这是设计材料，页面与题库不驱动运行程序 |

```sh
python -m unittest discover -s tests -v
python -m ariadne --help
```

测试使用虚构身份、临时目录和模拟的飞书调用。**请勿把命令行、数据库、同事档案或整个运行目录提供给他人。** 本地操作者被视为本人。把聊天文本直接交给命令行会破坏这个信任前提。

本项目采用 [MIT 许可证](LICENSE)。长期任务与定期复查的设计受到 [Cryochamber](https://github.com/GiggleLiu/cryochamber) 启发。本仓库可独立运行。
