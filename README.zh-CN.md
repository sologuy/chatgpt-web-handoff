# chatgpt-web-handoff（`cgh` + `cgimg`）

**用你日常那个 Chrome 里已登录的 ChatGPT Web 做独立审查或生成图片，
把结果取回本地。**

[English](README.md)

[![CI](https://github.com/sologuy/chatgpt-web-handoff/actions/workflows/ci.yml/badge.svg)](https://github.com/sologuy/chatgpt-web-handoff/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-%E2%89%A5%203.9-blue)](#快速开始)
[![deps](https://img.shields.io/badge/dependencies-none-brightgreen)](#快速开始)
[![platform](https://img.shields.io/badge/platform-macOS%20%7C%20Linux-lightgrey)](#边界这些得先看)

本地 agent（Claude Code / Codex / DSH…）擅长执行。但遇到根因判断、架构取舍、
出错代价高的改动时，你需要一个**独立视角**——换一个模型、换一套偏见，
而且它对被审的这段代码没有立场。

`cgh` 把当前任务打包成 `request.md`，通过 Chrome DevTools Protocol 驱动你
**那个已经登录着的** ChatGPT 标签页，再把回复解析成带
`verdict` / `findings` / `recommended_actions` 的 `result.md`。

`cgimg` 复用同一套浏览器连接生成图片，支持参考图，并把图片保存到本地。
两个 Skill 可以分别安装；两个 CLI 和共享模块都在这个仓库里。

不装浏览器插件、不用 Native Messaging、不自建 Broker、不另起 Chrome Profile。
全程不读取、不复制、不持久化任何凭证——它用的就是你已经登录好的那个会话。

---

## v0.7.6 · 2026-12-13

- **GPT-6.3 与「较早模型」子菜单适配**：`EXPECTED_MODELS` 纳入 `GPT-6.3` / `GPT-6.3 Astra`；适配 `GPT-6.3` 将 `<span role="slider" aria-hidden="true">` 嵌套在可用 `[role="menuitem"][aria-label="强度"]` 内的结构并修复 `aria-label` 识别；补齐 `较早模型 / Legacy models` 懒加载子菜单归属校验（`aria-controls` / `aria-labelledby`）、模型列表切换与多选中歧义阻断，保留对旧模型回读的可审计性。
- **粘贴卡片、折叠草稿与注入完整性**：精确区分显式单张卡片与多卡片列表容器（`_isExplicitCardAttr`、修复中文列表标签边界、剥离无标签按钮内 SVG `<title>`）；保护万字以上正文字段折叠为芯片时的跨重试/清理原子性（`reuse_pending_chat` / `clear_verified_draft` / `_CLEAR_COMPOSER_JS`）；注入后校验改为保留行首缩进（`_preserve_space_norm`）防代码块丢空格；`wait_conversation_url` 对折叠卡片改为强校验提示词唯一前缀匹配（`startswith`）。
- **导航白名单、发送守卫与生图归属**：抽离单次 `page.url()` 原子核验 `require_host_and_path()` 覆盖上传、发送、轮询与 `cgimg` 取图，`save_failed_page` 与失败诊断前强制 `guard_host()`；`_SEND_BTN` 优先限定当前 `form` 作用域；`_installSendGuard` 补齐祖先链监听、`CharacterData`/属性防篡改、`{once: true}` 清理、安装异常回滚及 `_isCleanSentNow()` 提交后收尾免疫；`read_image_state` 按规范文件 ID 排除参考图并锁定首轮 `_lastReply()` 边界。
- **日志与截图脱敏加固**：修复 URL 查询参数 `)`/`]` 边界截断泄漏，加固 AX Tree 嵌套 `sources`、连续重复认证 Scheme 与拆分数字敏感值的递归脱敏及 `secret_bag` 清理；`failed-page.webp` 遮罩强制校验 `<style>.sheet` 生效、覆盖内联 `!important` 并核验真实计算样式 `blur >= 4px`。

## v0.7.5 · 2026-12-09

- **2026-12-09 ChatGPT Web 改版适配**：`EXPECTED_MODELS` 纳入新版模型菜单首项 `默认` / `Default`，同时移除 `_MODEL_CHECKED` 找不到选中项时回退首项的兜底并在模型未识别时阻断发送；`_COMPOSER` 优先级 ① 补齐 `使用 ChatGPT Work` / `Use ChatGPT Work`。
- **上传卡片解析与一对一核对修复**：统一 `_upBtns()` 与 `_upNames()` 解析逻辑，严格配对剥离外层引号、显式排除中英文粘贴文本卡片并支持无扩展名文件（如 `Makefile`），彻底修复 `“三联体”...pdf` 等引号开头文档被误删开头引号的问题；文件名核对改为完整 basename 一对一消费，并兼容服务端将上传图片转码为 `.webp` 与 `(N)` 重名编号。
- **上传框严选与 0/N 防呆加固**：优先选择启用态通用附件框（`附加文件` / `accept=""`），多文件请求强制 `multiple` 且非图片绝不回退 `image/*` 框；首传满 15s 仍零卡片且无上传活动增量时清空 `input.value` 重投 1 次并附诊断详情；`cgh` 与 `cgimg` 发送前在锁内增加只读附件复验。
- **首页未发草稿任务优先清理**：`cgh` 与 `cgimg` 统一在确认安全根首页后自动清空 IndexedDB 带出的未发草稿并验空继续，避免日常任务被历史草稿拦停（已有消息或生成中仍严格拦停；`doctor --deep` 仍只读不清草稿）。
- **导航与解冻边界加固**：`open_page` 窄范围重试导航切换期瞬态执行上下文错误（不吞掉目标关闭或永久错误）；`_verify_awake` 循环退出与终判统一校验 `visible + focus + rAF + timer` 且遵守总预算；`cgh submit` 遇 `ui_changed` 同步保存 `failed-page.webp` 与 `failed-snapshot.txt`。

## v0.7.4 · 2026-11-26

- **GPT-6.2 模型与五档推理适配**：`EXPECTED_MODELS` 纳入 `GPT-6.2 Astra` 与 `GPT-6.2 Sol`；新增 `light`（`轻度`）和 `max`（`最高`）两个正式档位，保留 `instant` / `medium` 兼容旧模型且绝不静默跨档映射；「最高档/最高模式」映射为 `max`，「顶配/Pro」保持 `pro`，避免业务正文词误判。
- **超长粘贴文本附件卡片适配**：按定位优先级识别新版「移除粘贴的文本附件」按钮及「在文本框中显示」文案，支持异步上传完成前等待发送按钮就绪，清理时优先直点移除键，杜绝误触回退造成卡片与正文双份粘贴。
- **跨标签页首页草稿隔离**：新开首页自动带出其他 `cgh` 作业的纯文本 `# Handoff hf_...` 草稿时，仅清空本页后继续（不影响已打开的旧页），非 Handoff 个人草稿与含附件/芯片现场仍严格停下保护。
- **发送加固与诊断留痕**：兼容纯附件无正文场景的发送判据；二次补刀对 `<button type="submit">` 走原生点击触发标准表单提交；`send_not_taken` 附带附件计数、发送按钮可用态与页面弹窗/提示信息。
- **英文档位读数兼容**：兼容英文滑块 `aria-describedby` 中省略 `item` 的格式。

## v0.7.3 · 2026-11-05

- **核对回复是否结束**：缺完整哨兵时，结合本轮完成状态与全文指纹稳定判定，避免正文停顿或等长变化被提前收取。
- **恢复不完整结果**：`poll/wait --resume` 支持重新收取 `no_sentinel`，保留不同的旧原文，不重发；仍遵守每仓单活跃作业。
- **手工取文与档位修正**：拒绝明确混入用户 Handoff 模板和助手回合的整页输入，保留正常引用；设备名称中的 `Pro` 不覆盖中文档位指令。
- **未提交轮询**：返回 `not_submitted`，保留原状态；已发送作业仍可在标签页关闭后按原对话 URL 恢复。
- **附件发送就绪**：首次点击前短暂等待禁用的发送按钮恢复，避免附件仍在处理时过早失败、重试又重复上传。

## v0.7.2 · 2026-11-05

- **核验输入框清空**：旧草稿清不掉就停止粘贴，避免重试时不断追加整份请求。
- **核对续聊归属**：前轮生成时不注入续聊，发送后核验本轮用户消息；其他作业的回复不会保存为本轮结果。长消息折叠后仍以首行 `# Handoff <job_id>` 辨认回合。
- **等待实际正文**：已挂载但尚无文字的助手节点保持等待，不提前保存为空结果；附件卡片不会遮住正文首行的作业编号。
- **恢复校验**：`confirm` 核验对话与本轮用户消息；`result_mismatch` 可在恢复正确页面后继续收取，不自动重发。

## v0.7.1 · 2026-11-01

- **说话人标题适配**：共享消息识别排除隐藏的打印用名字，修复答案已完成却读成0条消息并报 `ui_changed` 的问题。
- **兜底取文边界**：手工解析必须使用对应助手回复及本作业哨兵，整页文本不能作为回复原文。

## v0.7.0 · 2026-10-23

- **两个可选 Skill**：同一份仓库可只装 `chatgpt-handoff`、只装 `chatgpt-image-gen`，或两个都装。生图不依赖安装 handoff Skill。
- **共用浏览器代码**：两个 CLI 共用 ChatGPT UI 检查、raw CDP 传输、来源/账本辅助函数，以及覆盖设档位和发送的短时浏览器锁。
- **固定极高档生图**：`cgimg` 支持风格、比例和参考图，等待生成后保存图片，以 JSON 返回路径。
- **保留失败现场**：生图失败保留本次创建的标签页，并在已知时返回页面 ID 和对话 URL。发送未确认时绝不自动重投。

## v0.6.0 · 2026-10-23

`main` 是交付分支：通过验证的改动都会合并并推送到这里。需要固定版本时，使用发布 tag。

- **续聊可追加新附件**：用 `continue --from … --attach …`，继续同一个 ChatGPT 对话。
- **UI 适配与页面恢复**：支持模型回读、中英文档位标签、可见控件定位，以及经核对的未发送草稿恢复；深度自检会回收自身空白页。2026-10-23 真实提交回读为 **GPT-6 / Instant**，同时保留中文档位别名。
- **审查历史留痕**：可识别时记录发起 agent/会话；用 `outcome` 登记采纳决定，追加式账本保留历次更新。
- **统计修正与安全补漏**：`stats --json` 只输出 JSON，按集合差计算已完成但未处置的作业；`backfill --dry-run` 预览缺失事件，`--id` / `--event` 限定补写范围。账本写失败会明确告警，不因此重投 handoff。

本次发布代码通过了 **25 项干跑与真实浏览器提交**，包括故意让账本不可写、再在隔离账本补漏的验证。

## 快速开始

```bash
# 1. 可选装一个或两个 Skill；安装本身不需要 Chrome 或 Node
git clone https://github.com/sologuy/chatgpt-web-handoff.git
cd chatgpt-web-handoff
./scripts/install.sh                    # 只装 handoff，保持原有默认行为
# ./scripts/install.sh --skills image   # 只装生图
# ./scripts/install.sh --skills all     # 两个都装

# 2. 运行任一 CLI 前，Chrome 得开着远程调试端口：
#    （先完全退出 Chrome，再执行）
open -a "Google Chrome" --args --remote-debugging-port=9222     # macOS
# google-chrome --remote-debugging-port=9222                    # Linux

# 3. 在那个 Chrome 里正常登录 chatgpt.com

# 4. 自检
./bin/cgh doctor
```

`install.sh --skills handoff|image|all` 会把选中的 Skill symlink 到
`~/.claude/skills/`、`~/.agents/skills/`、`~/.codex/skills/`；已有 `~/.hermes`
时也会装到 `~/.hermes/skills/`。各 harness 读的是同一份主源。
脚本写入前会检查全部已选目标，遇到实体文件或目录就停止，不覆盖原件，也不删除未选的 Skill。
要隔离安装可设 `CGH_INSTALL_HOME=/path/to/install-root`，它只改变安装根目录。
只要 **Python ≥ 3.9，仅标准库**。不用 pip install，没有构建步骤，不常驻进程。
可选的 `--register-mcp` 需要 Node、npx 和 Claude Code；该 MCP 只用于诊断，
两个 CLI 正常运行都不依赖它。

## 怎么做 handoff

正常入口是 skill，在 Claude Code / Codex / DSH 里直接说：

```
/chatgpt-handoff  审一下上传模块的重试逻辑会不会导致重复扣费
```

也可以自己调 CLI：

```bash
CGH=./bin/cgh

$CGH new --action review -- "审一下重试逻辑会不会导致重复扣费"
$CGH new --action review --attach ./bug.png --attach ./trace.log -- "..."   # 带图片/文件
$EDITOR .chatgpt/web-handoff/<job_id>/request.md    # 把上下文填进去
$CGH submit --id <job_id>                            # 立刻返回，不阻塞
$CGH wait   --id <job_id>                            # 自己等到出结果
$CGH outcome --id <job_id> --status adopted --note "哪条建议真有用、哪条照做是坑"
```

`wait` 会自己轮询——不用有人守着问「好了没」。

续聊时补充文件，或查看、修复账本：

```bash
$CGH continue --from <previous_job_id> --attach ./supplement.pdf -- "请审查新增证据"
# 填新作业的 request.md，再用返回的子作业 job_id 提交并等待结果。
$CGH stats --json
$CGH backfill --dry-run --id <job_id> --event completed
# 核对预览后再执行：
$CGH backfill --id <job_id> --event completed
```

补漏保留原事件时间，不改 job/result 原件，也不推断 outcome。完成事件必须有合法结果块；
原始回答存在时，两者解析结果须一致。重复执行相同补漏不会追加重复事件。

| 命令 | 作用 |
|---|---|
| `new` / `continue` | 建作业 / 在**同一个** ChatGPT 对话里追问，可追加本轮附件 |
| `submit` | 上传附件、选推理档位、注入正文、发送、拿到对话 URL |
| `poll` / `wait` | 读一次进度 / 阻塞到裁决解析完成 |
| `outcome` | 记下建议有没有被采纳——这是唯一能让它进化的信号 |
| `stats` | 跨仓账本统计；`--json` 输出机器可读的汇总和明细 |
| `backfill` | 预览或补写缺失的创建/完成事件；支持 `--dry-run`、`--id`、`--event` |
| `doctor` | 开工自检：端口通不通、登没登录、找不找得到标签页、档位读不读得到 |
| `list` / `state` / `abort` / `confirm` / `parse` | 账本与手工兜底 |

## 怎么生图

使用 `--skills image` 或 `--skills all` 安装后，可以直接调用 Skill：

```
/chatgpt-image-gen  一只橘猫蹲在旧书店的木梯上，午后阳光斜射进来
```

也可以调 CLI：

```bash
./bin/cgimg "一只橘猫蹲在旧书店的木梯上" \
  --style "写实摄影，浅景深" --aspect 3:2 --out ./images

./bin/cgimg "把这个场景画成水彩" --ref ./reference.png --out ./images
```

`cgimg` **固定极高档（xhigh）**，在前台等待生成和保存完成，以 JSON 的 `images[].path`
返回落盘路径。`--ref` 可重复传入；`--note` 追加要求，`--max` 限制保存张数，
`--timeout` / `--interval` 控制等待，`--keep-tab` 让成功后仍保留对话页。
模型会实测回读；`--allow-model-drift` 明确放行预期列表外的模型，但不会降低推理档位。
完整参数见 `./bin/cgimg --help`。

失败会保留本次创建的标签页，并在已知时返回页面 ID 和对话 URL。
**遇到 `send_unknown`、生成超时、下载或保存失败，不要直接重跑：**原请求可能已经在生成，
或已经完成。先查看原对话。成功时默认只关闭本次创建的页，不动其他标签页。
下载不完整时，除已保存路径外还要检查逐图错误。

## handoff 取回来的是什么

`result.md` 存**未经改写的原始回复**，外加解析出的结构化块：

```
verdict: pass | revise | reject
confidence: 0.0-1.0
summary: <一句话结论>
findings: […]
recommended_actions: […]
missing_information: […]
```

不做「总结的总结」，不删少数派意见，不把不确定的结论写成确定的。
如果 ChatGPT 没按格式收尾，你拿到的是 `no_sentinel` 加原文——
**绝不会是模型编出来补上的字段**。
网页后来补全时，可用 `cgh wait --id <job_id> --resume` 重收；不同的旧原文会保存在
作业目录的 `raw-last-message.prev-<hash>.txt`。手工 `parse` 检出明确整页输入时返回
`full_page_input`，不替你裁剪或改写原文。

## 它是怎么工作的

```
你的 agent（Claude Code / Codex / DSH / Hermes）
   ├─ chatgpt-handoff → cgh → 仓库里的 request.md / result.md
   └─ chatgpt-image-gen → cgimg → --out 指定的图片文件
        两个 CLI 共用：
        cgh_common.py（来源、账本、浏览器锁）
        cgh_web.py（ChatGPT UI）→ cgh_cdp.py（raw CDP）
             → 127.0.0.1:9222 → 你已登录的 Chrome
```

浏览器那一整套编排在**代码里，不在提示词里**。这是刻意的：二十步带状态转换和分支的流程
本质是状态机，写成提示词就无法断言、无法 diff、无法回归——它不会报错，只会悄悄漂移。
每一步为什么这么写，都在 `bin/cgh_web.py` 的注释里。
Handoff 产物仍落在 `<你的仓库>/.chatgpt/web-handoff/<job_id>/`。

## handoff 的代码保证

下面每条都是代码里在查的，不是文档里许的愿：

- **档位不静默降级。** 请求的推理档位在 UI 里找不到，作业停在 `effort_not_found`
  并列出实际可选项，绝不会悄悄用低档跑完再把结果交给你。
- **档位设完要回读**，发送前再复验一次——推理档位是账号级偏好，
  另一个标签页随时可能把它改掉。
- **模型是实测回读的**，不是假设的（用 `CGH_EXPECTED_MODEL` 钉你自己的）。
- **页面白名单。** 任何点击前先确认 host 属于 `chatgpt.com` 或 `chat.openai.com`。
- **发送幂等。** 发出去了但对话 URL 没出现，会置 `send_unknown`——
  非终态，且拒绝自动重投。
- **你的原话被 sha256 冻结**并交叉校验，agent 改不了你要审什么，
  也换不掉你点名的档位。
- **产物在你仓库里默认 gitignore**——`request.md` 里装的是你的代码。

## 边界，这些得先看

- **在 macOS 上开发**。Linux 理论上能跑（代码路径里没有 macOS 专属的东西），但没实测过。
- **和 UI 耦合。** ChatGPT 会改版。改坏了某个锚点时你拿到的是 `ui_changed` 加现场快照，
  **不是一个错的答案**。修法是改 `bin/cgh_web.py`，代码注释写清了每个锚点是什么、为什么。
- **档位标签只匹配中英文。** 其他界面语言会明确失败在 `effort_not_found` 并列出实际看到的
  标签，把你的加进 `EFFORT_LABELS` 即可。
- **不写单元测试。** 这里的验证靠真跑——干跑测不出浏览器那一半。
  改动 `bin/` 后须真跑低档位 handoff 和生图，并包含带参考图的验证。
- **每个仓库同时只跑一个 handoff 作业**，用 lockfile 实拦。两个 CLI 共用
  `~/.cgh/browser.lock`，只锁设档位、模型/档位复验、发送与确认；上传、生成和下载都在锁外。
  这不提供批量运行或并发调度能力。
- **这是个人的、本地的、低频的工具。** 它不是 ChatGPT API 的替代品，不是共享服务，
  不做批量。自动化操作 Web 会话与服务条款的关系需要你自己判断，后果也由你承担。

## 参与贡献

见 [CONTRIBUTING.zh-CN.md](CONTRIBUTING.zh-CN.md) —— ChatGPT 改版把东西弄坏了、
或者想加你的界面语言，从那里开始。

## 许可

MIT，见 [LICENSE](LICENSE)。
