"""ChatGPT Web 编排 —— 把 v1 里散在 Skill 提示词里的二十来步浏览器操作固化成确定性流程。

每一步的做法都来自真实 handoff 的实测，逐处写在下面的注释里：
- 档位子菜单要先展开「显示高级选项」才暴露「推理强度」行
- 正文注入必须走 paste 事件；敲键盘会在换行处提前发送
- 发送后 URL 要等到服务端真 id，中间会短暂停在 /c/WEB:<临时id>
"""

import base64
import hashlib
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

import cgh_cdp as cdp
from cgh_cdp import CdpError

CHATGPT_HOSTS = {"chatgpt.com", "chat.openai.com"}

# 本项目只调推理强度、不切模型。模型钉死在这里，实测漂了就停下报人，
# 不要闷头用另一个模型跑完再交付——那是「能跑通但语义错误」那一类缺陷。
# 模型升级时改这一行（Skill 是热加载的，不用重启会话）。
# 2026-09-06 起模型选择项里多了「最新」，而且它是默认选中项——它是个别名，
# 不是具体模型名。所以这里从「钉死一个名字」改成「一组允许的选中项」：
# 仍然能发现「账号被切到别的模型」，但不会因为官方把默认项改成别名就每次都拦。
# 实测到的原值照旧记进 job.json，审计链不受影响。
# 2026-10-08 实测当前选中项为 GPT-6，经用户确认纳入允许列表。
# 2026-11-26 实测默认模型升级为 GPT-6.2 Astra，经用户确认纳入 GPT-6.2 Astra / GPT-6.2 Sol。
# 2026-12-09 实测模型下拉首项从「选用多种模型」改为「默认」，纳入 默认 / Default（仍要求精确选中）。
EXPECTED_MODELS = [x.strip() for x in
                   os.environ.get("CGH_EXPECTED_MODEL",
                                  "默认,Default,最新,Latest,GPT-5.6 Sol,GPT-6,GPT-6.2 Astra,GPT-6.2 Sol").split(",")
                   if x.strip()]
EXPECTED_MODEL = EXPECTED_MODELS[0]          # 报错文案用

# 页面加载/控件就绪的等待上限。30s 实测太紧：两个标签页同时加载时，composer 要 33s
# 才挂载，会把「还没加载完」误报成 ui_changed（ChatGPT 改版）。这两件事的处置完全不同，
# 误报的代价是让人去查一个根本不存在的改版。
# 2026-09-06 实测：ChatGPT 首屏光等 #prompt-textarea 就要 40 秒，档位按钮再 23 秒，
# 两步加起来超过原来 60 秒的单步预算，卡在边界上——同样的代码时成时败。
# 页面变重了，不是结构变了，所以调预算而不是改定位逻辑。
PAGE_TIMEOUT = int(os.environ.get("CGH_PAGE_TIMEOUT", "150"))

# 每档的标签候选。中文项是 2026-08-19 实测（界面语言 zh-CN）；
# 2026-10-08 实测英文五档 Instant / Medium / High / Extra High / Pro；
# 2026-11-26 实测 GPT-6.2 Astra 五档为 轻度 / 高 / 极高 / 最高 / Pro（新增 light / max，
# 保留 instant / medium 兼容旧模型，不静默把 instant 映射到轻度）。
# 首项是"想要的那个"，用于日志与回读比对。
EFFORT_LABELS = {
    "instant": ["即时", "极速", "Instant"],
    "light": ["轻度", "Light", "Low"],
    "medium": ["中", "Medium"],
    "high": ["高", "High"],
    "xhigh": ["极高", "Extra High", "XHigh"],
    "max": ["最高", "Max", "Highest"],
    "pro": ["Pro"],
}


def _labels(effort):
    return EFFORT_LABELS.get(effort, [effort])


class WrongPage(CdpError):
    pass


class ConversationBusy(CdpError):
    pass


class EffortNotFound(CdpError):
    def __init__(self, wanted, available):
        super().__init__(f"档位 {wanted} 不在可选项里：{available}")
        self.wanted = wanted
        self.available = available


class UploadMismatch(CdpError):
    pass


# ---------------------------------------------------------------- JS 片段

_COMPOSER = """(() => {
  const visible = e => { const r = e.getBoundingClientRect(); return getComputedStyle(e).visibility !== 'hidden' && r.width > 0 && r.height > 0; };
  const named = [...document.querySelectorAll('[role="textbox"][contenteditable="true"]')].find(e =>
    /^(询问 ChatGPT|使用 ChatGPT Work|Ask ChatGPT|Message ChatGPT|Use ChatGPT Work)$/.test(e.getAttribute('aria-label') || '')
    && e.closest('form') && visible(e));
  return named || [...document.querySelectorAll('#prompt-textarea,[data-composer-markdown]')]
    .find(e => e.closest('form') && visible(e)) || null;
})()"""

_EFFORT_BTN = """(() => {
  const visible = b => { const r = b.getBoundingClientRect(); return getComputedStyle(b).visibility !== 'hidden' && r.width > 0 && r.height > 0; };
  // 2026-10-08：对话页保留隐藏的首页 form；先按无障碍名称找可见按钮。
  const named = [...document.querySelectorAll('button,[role="button"]')].find(b =>
    /^(选择 ChatGPT 模型|Choose ChatGPT model|Select ChatGPT model)$/.test(b.getAttribute('aria-label') || '') && visible(b));
  if (named) return named;
  const composer = """ + _COMPOSER + """;
  const form = composer && composer.closest('form');
  if (!form) return null;
  const btns = [...form.querySelectorAll('button[aria-haspopup="menu"]')]
    .filter(b => b.getAttribute('data-testid') !== 'composer-plus-btn' && visible(b));
  return btns.length ? btns[btns.length - 1] : null;
})()"""

_SEND_BTN = """(() => {
  // 与档位按钮一样，先排除隐藏首页 form 中的同名发送按钮。
  const visible = b => { const r = b.getBoundingClientRect(); return getComputedStyle(b).visibility !== 'hidden' && r.width > 0 && r.height > 0; };
  const named = [...document.querySelectorAll('button,[role="button"]')].find(b =>
    /^(发送|Send prompt)$/.test(b.getAttribute('aria-label') || '') && visible(b));
  return named || [...document.querySelectorAll('[data-testid="send-button"]')].find(visible) || null;
})()"""

_STOP_BTN = """(() => {
  // Pro 的停止按钮可出现在 form 外；完成后隐藏表单又会残留旧按钮。
  const visible = b => { const r = b.getBoundingClientRect(); return getComputedStyle(b).visibility !== 'hidden' && r.width > 0 && r.height > 0; };
  const named = [...document.querySelectorAll('button,[role="button"]')].find(b =>
    /^(停止|停止生成|Stop|Stop generating|Stop response)$/.test(b.getAttribute('aria-label') || '') && visible(b));
  return named || [...document.querySelectorAll('[data-testid="stop-button"]')].find(visible) || null;
})()"""

_PICKER = '[data-testid="composer-intelligence-picker-content"], [role="menu"]:has([role="slider"])'

# 2026-09-29：新版移除了 data-message-author-role 与 article，但保留了
# 无障碍说话人标题。必须按消息边界取正文，不能从 body 截字符串：用户提示词
# 本身就带本轮哨兵，把它当助手回复会在生成前错误地判定完成。
_MESSAGES_JS = r"""
    const _visible = e => {
            const s = getComputedStyle(e), r = e.getBoundingClientRect();
            if (s.visibility === 'hidden' || s.display === 'none') return false;
            // 图片回合用 display:contents 包装，容器无矩形，但内容仍可见。
            return (r.width > 0 && r.height > 0)
                || (s.display === 'contents' && [...e.children].some(_visible));
    };
    const _messages = role => {
        const name = role === 'assistant' ? /^(ChatGPT 说：|ChatGPT said:)$/
                                         : /^(你说：|You said:)$/;
        // 标题含隐藏的打印用名字；innerText 排除它，避免读成“ChatGPT 说：ChatGPT”。
        const headings = [...document.querySelectorAll('h1,h2,h3,h4,h5,h6,[role="heading"]')]
            .filter(h => name.test((h.getAttribute('aria-label') || h.innerText).trim()));
        const modern = headings.filter(h => role === 'assistant'
            ? h.getAttribute('data-conversation-role') === 'assistant'
            : h.nextElementSibling?.querySelector('[data-user-message-bubble]'));
        const rendered = modern.map(h => role === 'assistant'
            ? h.parentElement : h.nextElementSibling).filter(_visible);
        if (rendered.length) return rendered;
        return [...document.querySelectorAll('[data-message-author-role="' + role + '"]')].filter(_visible);
    };
    const _messageText = el => {
        if (!el) return '';
        const heading = [...el.children].find(e => e.getAttribute('data-conversation-role') === 'assistant');
        if (heading) {
            return [...el.children].filter(e => e !== heading)
                .map(e => e.innerText).join('\n').trim();
        }
        return el.innerText;
    };
    const _messageCount = () => _messages('assistant').length + _messages('user').length;
    const _lastReply = () => {
        const a = _messages('assistant'), u = _messages('user');
        const last = a[a.length - 1], user = u[u.length - 1];
        if (!last || !user) return last;
        const order = user.compareDocumentPosition(last);
        return (order & Node.DOCUMENT_POSITION_FOLLOWING)
            && !(order & Node.DOCUMENT_POSITION_DISCONNECTED) && !user.contains(last) ? last : null;
    };
"""


def _wait(page, expr, what, timeout=20, interval=0.3):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if page.evaluate(expr):
            return True
        time.sleep(interval)
    raise CdpError(f"等待超时（{timeout}s）：{what}")


# ---------------------------------------------------------------- 白名单

def guard_host(page):
    """硬约束 §6.2：任何交互前先确认 host，不匹配立即抛错，不试探。"""
    host = page.host()
    if host not in CHATGPT_HOSTS:
        raise WrongPage(f"目标页 host={host}，不在白名单 {sorted(CHATGPT_HOSTS)}")
    return host


def check_login(page):
    return page.evaluate(
        "!/\\/auth|\\/login/.test(location.pathname) && !!" + _COMPOSER + ""
    )


# ---------------------------------------------------------------- 开新会话

def _find_blank_chat(owned_ids=()):
    """找一个可复用的空白新会话页。

    五条同时成立才复用：**是我们自己开过的**（targetId 在 owned_ids 里）、URL 是根路径、
    没有任何消息、输入框是空的、**没有遗留附件**。

    最后一条是 2026-08-21 补的：附件不随 selectAll+delete 消失，上一个作业失败后
    可能在页面上留下 chip。复用这种页面会把别人的上下文一起发出去，还返回成功。
    这里不做清理、直接跳过——脏页面另开一个更省事，清理留给 inject() 自己那次。

    「是我们自己开过的」这条不能省：光看页面形态，会把用户刚手动开、正准备自己用的
    空白 ChatGPT 页抢过来打字。这是用户日常在用的 Chrome。
    """
    owned = set(owned_ids)
    if not owned:
        return None, None
    for p in cdp.list_pages():
        if p.get("id") not in owned:
            continue
        if p.get("url", "").rstrip("/") not in ("https://chatgpt.com", "https://chat.openai.com"):
            continue
        try:
            page = cdp.attach(p["id"])
            clean = page.evaluate(
                "(() => {" + _MESSAGES_JS + " return _messageCount() === 0"
                " && !!" + _COMPOSER + ""
                " && " + _COMPOSER + ".innerText.trim() === ''; })()"
            )
            if clean and (count_chips(page) or count_uploads(page)):
                clean = False          # 有遗留附件或上传件，这页不能用
            if clean:
                return page, p["id"]
            page.close()
        except (CdpError, OSError):
            # 冻结的页 evaluate 永不返回，socket 抛的是裸 TimeoutError（OSError 子类）。
            # 这只说明这一页不能复用，不该让整个 submit 陪葬。
            continue
    return None, None


def _capture_fail_dir(page, on_fail_dir):
    if on_fail_dir is None:
        return None
    try:
        guard_host(page)
        save_failed_page(page, on_fail_dir)
    except (CdpError, OSError) as se:
        return str(se)
    return None


def open_new_chat(timeout=PAGE_TIMEOUT, owned_ids=(), on_page=None, on_fail_dir=None):
    """开一个干净的新会话页，绝不复用用户已有的对话页。

    owned_ids 仅限调用方当前作业的 targetId，不跨作业回收历史页面。
    """
    page, target_id = _find_blank_chat(owned_ids)
    if page is None:
        page, target_id = cdp.open_page(
            "https://chatgpt.com/", timeout=timeout, on_created=on_page,
            on_timeout=(lambda p: _capture_fail_dir(p, on_fail_dir)) if on_fail_dir is not None else None,
        )
    elif on_page:
        try:
            on_page(target_id)
        except Exception:
            page.close()
            raise
    try:
        # 后台新标签页会被 Chrome 立刻降频（页面一多尤其明显），第一次 evaluate
        # 可能直接超时而不是返回慢。所以先把它唤醒——unfreeze 自带 30s 预算和重试，
        # 主线程忙不会误判，反过来省掉后面每一次 evaluate 都要自己扛超时。
        page.unfreeze()
        guard_host(page)
        _wait(page, "!!" + _COMPOSER + "", "输入框就绪", timeout)
        _wait(page, f"(() => {{ const b = {_EFFORT_BTN}; return !!b && b.getBoundingClientRect().width > 0; }})()",
              "档位按钮就绪", timeout)
        if not check_login(page):
            raise CdpError("ChatGPT 未登录或被跳到登录页")
    except Exception as exc:
        diag_warn = None
        if (on_fail_dir is not None and not isinstance(exc, WrongPage)
                and "未登录" not in str(exc) and "登录页" not in str(exc)):
            diag_warn = _capture_fail_dir(page, on_fail_dir)
        page.close()          # 只断 WS，标签页留着给人看现场
        if diag_warn:
            if isinstance(exc, CdpError):
                raise CdpError(f"{exc}（{diag_warn}）") from exc
            if isinstance(exc, OSError):
                raise OSError(f"{exc}（{diag_warn}）") from exc
        raise
    return page, target_id


# ---------------------------------------------------------------- 档位

def read_effort(page):
    """当前推理强度。

    新版 UI 只在菜单展开时才显示它（旧版能直接从 composer 按钮上读），
    所以这里自己负责展开再还原。调用方不必关心——发送前复验和 doctor
    都是这么用的，让它们各自去开菜单只会把这件事重复三遍还容易漏。
    """
    opened = False
    if not _picker_open(page):
        _open_picker(page)
        opened = True
    try:
        st = page.evaluate(_EFFORT_STATE)
        return (st or {}).get("label")
    finally:
        if opened:
            _escape(page)


def list_effort_options(page):
    """枚举全部档位。会推动滑块，所以只在出错要报「实际有哪些档」时调。"""
    _, seen = _walk_efforts(page, [])
    return [{"label": x, "checked": None} for x in seen]


# 2026-08-28 改版：推理强度从「展开高级选项 → 点菜单项」变成了**一个 5 档滑块**，
# 只能用左右方向键推，点不动。同时「模型」不再折叠在高级选项里，直接是一组
# menuitemradio——注意 list_effort_options 以前正是靠 menuitemradio 取档位的，
# 现在那里装的是模型，照旧用会把模型名当成档位选项返回。
_SLIDER_CTRL = f"""(() => {{
  const g = document.querySelector('{_PICKER}');
  if (!g) return null;
  return [...g.querySelectorAll('[role=menuitem]')]
    .find(e => /^(能力|强度|Capability|Intensity|Effort)$/i.test(e.getAttribute('aria-label') || '')) || null;
}})()"""

# 当前档位读 aria-describedby 指向的实时描述：「极高，第 4 项，共 5 项。」
# 比 aria-valuenow 可靠——序号到名字的映射是 ChatGPT 定的，我们不该自己硬编。
_EFFORT_STATE = f"""(() => {{
  const g = document.querySelector('{_PICKER}');
  if (!g) return null;
  const s = g.querySelector('[role=slider]');
  const c = [...g.querySelectorAll('[role=menuitem]')]
    .find(e => /^(能力|强度|Capability|Intensity|Effort)$/i.test(e.getAttribute('aria-label') || ''));
  const ids = c ? (c.getAttribute('aria-describedby') || '').split(/\\s+/) : [];
  const txt = ids.map(i => (document.getElementById(i) || {{}}).innerText || '').join(' ');
  const m = txt.match(/^\\s*([^，,]+)[，,]\\s*第\\s*(\\d+)\\s*项/)
         || txt.match(/^\\s*([^,]+),\\s*(?:item\\s*)?(\\d+)\\s*of\\s*(\\d+)/i);
  return {{now: s ? +s.getAttribute('aria-valuenow') : null,
           min: s ? +s.getAttribute('aria-valuemin') : null,
           max: s ? +s.getAttribute('aria-valuemax') : null,
           label: m ? m[1].trim() : null}};
}})()"""

# Pro 档时这个开关显示「6 Pro」，其余档位显示档位名本身。
# 「最新」这个别名看不出实际跑的是哪个模型，这里是唯一的旁证，值得记一笔。
_MODEL_TOGGLE = f"""(() => {{
  const g = document.querySelector('{_PICKER}');
  if (!g) return null;
  const t = [...g.querySelectorAll('[role=menuitem]')]
    .find(e => /选择模型|Select model/i.test(e.getAttribute('aria-label') || ''));
  return t ? (t.innerText || '').replace(/\\s+/g, ' ').trim() : null;
}})()"""

# 2026-12-09：模型菜单首项改为「默认」，不能在读不到 aria-checked=true 时回退取首项，
# 否则模型识别失效会被静默当成「默认」放过。必须恰好有一个选中项。
_MODEL_CHECKED = f"""(() => {{
  const g = document.querySelector('{_PICKER}');
  if (!g) return null;
  const checked = [...g.querySelectorAll('[role=menuitemradio]')]
    .filter(x => x.getAttribute('aria-checked') === 'true');
  if (checked.length !== 1) return null;
  return checked[0].innerText.replace(/\\s+/g, ' ').trim() || null;
}})()"""

_LEFT, _RIGHT = ("ArrowLeft", 37), ("ArrowRight", 39)


def _focus_slider(page):
    ok = page.evaluate("(() => { const c = " + _SLIDER_CTRL + "; if (c) c.focus(); return !!c; })()")
    if not ok:
        raise CdpError("定位失败：档位滑块（能力）")


def _effort_state(page):
    st = page.evaluate(_EFFORT_STATE)
    if not st or st.get("label") is None or st.get("now") is None:
        raise CdpError("定位失败：读不到档位滑块的当前值")
    return st


def _walk_efforts(page, wants):
    """从最低档一路推到最高，边推边记标签；碰到目标就停在那儿。

    返回 (命中的标签 or None, 走过的全部标签)。
    没有别的办法枚举——滑块只暴露当前这一档的名字，序号到名字的映射
    是 ChatGPT 定的，硬编在代码里改版就会错。
    """
    _focus_slider(page)
    st = _effort_state(page)
    page.press(*_LEFT, times=st["max"] - st["min"])          # 先归零
    seen = []
    for i in range(st["max"] - st["min"] + 1):
        cur = _effort_state(page)["label"]
        seen.append(cur)
        if cur in wants:
            return cur, seen
        if i < st["max"] - st["min"]:
            page.press(*_RIGHT)
    return None, seen


def _escape(page, times=2):
    for _ in range(times):
        page.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "windowsVirtualKeyCode": 27})
        page.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "windowsVirtualKeyCode": 27})
        time.sleep(0.2)


def _picker_open(page):
    return bool(page.evaluate(f"!!document.querySelector('{_PICKER}')"))


def _open_picker(page, attempts=3):
    """点开档位菜单。这个按钮是 toggle，所以每次都要先确认状态再决定点不点。"""
    for _ in range(attempts):
        if _picker_open(page):
            return
        page.click_js(_EFFORT_BTN, "composer 档位按钮")
        deadline = time.time() + 5
        while time.time() < deadline:
            if _picker_open(page):
                return
            time.sleep(0.25)
    raise CdpError("等待超时：档位菜单展开")


def configure(page, effort):
    """展开档位选择器，读回模型名，必要时改推理强度。

    返回 {model, effort_actual, available, touched}。

    这里刻意不做「已是目标档位就跳过」的优化：模型和当前档位都只在菜单里可见，
    不展开就读不到；而模型是钉死的（本项目只调推理强度、不切模型），
    每次提交都必须实测一眼，不能靠假设。
    """
    wants = _labels(effort)
    want = wants[0]
    # 复用的标签页上可能残留着上一轮打开的菜单。不先清场就点，等于把它关掉。
    _escape(page, 2)
    _open_picker(page)

    model = page.evaluate(_MODEL_CHECKED)
    toggle = page.evaluate(_MODEL_TOGGLE)
    st = _effort_state(page)

    if st["label"] in wants:
        _escape(page)
        return {"model": model, "model_toggle": toggle,
                "effort_actual": st["label"], "available": [], "touched": False}

    before = st["now"]
    hit, seen = _walk_efforts(page, wants)
    if hit is None:
        # 没这一档就把滑块推回原位再报错——不能让一次失败的提交顺手改掉
        # 账号级的推理强度偏好，那会影响下一个作业。
        cur = _effort_state(page)["now"]
        if cur != before:
            key, vk = (_RIGHT if before > cur else _LEFT)
            page.press(key, vk, times=abs(before - cur))
        _escape(page)
        raise EffortNotFound(want, seen)

    # 回读复验：滑块是异步更新的，不复验就可能把「还没生效」当成功。
    settled = _effort_state(page)["label"]
    if settled not in wants:
        _escape(page)
        raise CdpError(f"档位没设上：要 {want}，滑块停在 {settled}")
    # 档位改过之后 toggle 会跟着变（Pro 档显示「6 Pro」），要重读——
    # 而且必须赶在 _escape 关掉菜单之前，菜单一关就什么都读不到了。
    toggle = page.evaluate(_MODEL_TOGGLE)
    _escape(page)
    return {"model": model, "model_toggle": toggle,
            "effort_actual": settled, "available": seen, "touched": True}


def _js_str(s):
    import json as _json
    return _json.dumps(s, ensure_ascii=False)


# ---------------------------------------------------------------- 正文

# 附件 chip 的锚点。
# 2026-11-26 实测新版卡片新增右上角删除键（aria-label="移除粘贴的文本附件"），
# 展开文案也从「在文本字段中显示」改成「在文本框中显示」，且刚粘贴转成卡片时
# 往往只暴露移除键。按定位优先级 ① a11y role+name 优先计数移除键，不存在时再
# 回退 ② 可见文案，避免同一张卡片同时命中两处导致双计数。
_CHIPS_JS = """
    // 输入框可能还没渲染出来（续聊时接上已有对话页尤其常见）。
    // 不判空的话这里直接抛 TypeError: ... reading 'closest'，
    // 而调用方看到的是一个跟 DOM 完全不沾边的报错，很难往「页面没加载完」上想。
    const _composer = """ + _COMPOSER + """;
    const _form = (_composer && _composer.closest('form')) || document.body;
    const _chipRmBtns = () => [..._form.querySelectorAll('button,[role=button]')].filter(
        b => /^(移除粘贴的文本附件|Remove pasted text(?: attachment)?)$/i.test((b.getAttribute('aria-label') || '').trim()));
    const _hit = e => /在文本(?:字段|框)中显示|Show in text (?:field|box)/i.test(e.textContent);
    const chips = () => {
        const rm = _chipRmBtns().length;
        if (rm) return rm;
        return [..._form.querySelectorAll('*')]
            .filter(e => _hit(e) && ![...e.children].some(_hit)).length;
    };
"""

# 量「会被发出去的文本」，不是量渲染结果。
# ChatGPT 会把粘进来的 URL 转成 inline selection pill（一个 contenteditable=false 的
# <span>，完整 URL 存在 data-id 里，显示时藏掉 scheme+host 并另起一行）。
# 于是 innerText 比原文短——2026-08-22 实测一条 GitHub 链接就少 18 字，
# 正好顶穿容差，把一发完全正常的提交判成注入失败。
# 另外整段正文只落在一个 <p> 里，换行是 <br>，所以不能按段落切。
_TEXT_JS = r"""
    const _logical = () => {
        const el = """ + _COMPOSER + r""";
        if (!el) return '';
        const out = [];
        const walk = n => {
            if (n.nodeType === 3) { out.push(n.data); return; }
            if (n.nodeType !== 1) return;
            if (n.tagName === 'BR') { out.push('\n'); return; }
            if (n.hasAttribute('data-inline-selection-pill'))
                { out.push(n.getAttribute('data-id') || n.innerText); return; }
            const block = /^(P|DIV|LI|BLOCKQUOTE|PRE|H[1-6])$/.test(n.tagName);
            if (block && out.length && !out[out.length - 1].endsWith('\n')) out.push('\n');
            [...n.childNodes].forEach(walk);
        };
        [...el.childNodes].forEach(walk);
        return out.join('');
    };
"""

_CLEAR_COMPOSER_JS = """
    const _clearComposer = async (el, rootOnly=false) => {
        if (rootOnly && !_safeRoot()) return 'not_safe_root';
        if (!_logical().trim()) return 'ok';
        el.focus();
        if (rootOnly && !_safeRoot()) return 'not_safe_root';
        if (document.activeElement !== el) return 'failed';
        const selection = window.getSelection(), range = document.createRange();
        range.selectNodeContents(el);
        selection.removeAllRanges();
        selection.addRange(range);
        if (rootOnly && !_safeRoot()) return 'not_safe_root';
        document.execCommand('delete');
        await new Promise(r => setTimeout(r, 150));
        if (rootOnly && !_safeRoot()) return 'not_safe_root';
        return (el.isConnected && document.activeElement === el && !_logical().trim()) ? 'ok' : 'failed';
    };
"""

_SAFE_ROOT_JS = """
    const _safeRoot = () => {
        const c = """ + _COMPOSER + """;
        const r = c && c.getBoundingClientRect();
        return location.pathname === '/' && !!r && r.width > 0 && r.height > 0
            && _messageCount() === 0 && !(""" + _STOP_BTN + """);
    };
"""

_PASTE_JS = """
    const el = """ + _COMPOSER + """;
    if (!el) return {ok: false, why: 'no_composer'};
""" + _TEXT_JS + _CHIPS_JS + _MESSAGES_JS + _SAFE_ROOT_JS + _CLEAR_COMPOSER_JS + """
    const before = _messageCount();
    const chips_before = chips();
    if (ARG.root_only && !_safeRoot())
        return {ok: false, why: 'not_safe_root'};
    el.focus();
    if (ARG.clear) {
        const cr = await _clearComposer(el, !!ARG.root_only);
        if (cr === 'not_safe_root')
            return {ok: false, why: 'not_safe_root'};
        if (cr !== 'ok')
            return {ok: false, why: 'composer_clear_failed'};
    }
    if (ARG.root_only && !_safeRoot())
        return {ok: false, why: 'not_safe_root'};
    if (ARG.text.length > 0 || !ARG.root_only) {
        const dt = new DataTransfer();
        dt.setData('text/plain', ARG.text);
        el.dispatchEvent(new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true}));
    }
    // 2026-09-28 新版 composer（ProseMirror、无 #prompt-textarea）不吃合成 paste 事件：
    // 粘贴后仍是空的、也没转成附件，就改用原生 insertText，逐行插入、换行走 insertParagraph。
    // 2026-11-26：超长正文转文本附件卡片需要短暂异步挂载，固定 400ms 易误触 fallback
    // 造成卡片与内联双份内容；改为最多 1500ms 短轮询，一落位即跳出。
    if (ARG.text.trim().length > 0) {
        const pasteDeadline = Date.now() + 1500;
        while (Date.now() < pasteDeadline) {
            await new Promise(r => setTimeout(r, 150));
            if (_logical().trim().length > 0 || chips() > chips_before) break;
        }
        if (_logical().trim().length === 0 && chips() === chips_before) {
            el.focus();
            ARG.text.split('\\n').forEach((ln, i) => {
                if (i) document.execCommand('insertParagraph');
                if (ln) document.execCommand('insertText', false, ln);
            });
        }
    }

    // 不是 sleep 后拍一张照：超长正文转附件要走「清空 composer → 建附件 → chip 出现 →
    // 可发送」好几步，固定等待会采样到中间态。这里轮询到形态稳定为止。
    const want = ARG.text.trim().length;
    const deadline = Date.now() + ARG.budget;
    let last = null, stable = 0;
    while (Date.now() < deadline) {
        await new Promise(r => setTimeout(r, 250));
        const now = {len: _logical().trim().length, chips: chips()};
        const settled = (now.len >= want * 0.99) || (now.len === 0 && now.chips > chips_before);
        if (last && now.len === last.len && now.chips === last.chips) {
            if (++stable >= 2 && settled) break;
        } else { stable = 0; }
        last = now;
    }
    const sendBtn = """ + _SEND_BTN + """;
    return {ok: true, len: _logical().trim().length,
            inner_len: el.innerText.trim().length,
            chips_before: chips_before, chips_after: chips(),
            send_enabled: sendBtn ? !sendBtn.disabled : null,
            msgs_delta: _messageCount() - before};
"""

# 清残留附件：selectAll+delete 只清 composer，**清不掉附件**（2026-08-21 实测）。
# 2026-11-26 新版卡片自带「移除粘贴的文本附件」移除键，优先直点删除；
# 旧版卡片没有移除键时，继续回退点「在文本框/字段中显示」还原成内联文本再删。
_DROP_CHIPS_JS = """
""" + _TEXT_JS + _CHIPS_JS + _MESSAGES_JS + _SAFE_ROOT_JS + _CLEAR_COMPOSER_JS + """
    const el = """ + _COMPOSER + """;
    if (!el) return {chips: chips(), composer: -1, why: 'no_composer'};
    const rootOnly = !!(ARG && ARG.root_only);
    for (let i = 0; i < 12 && _chipRmBtns().length > 0; i++) {
        if (rootOnly && !_safeRoot()) return {chips: chips(), composer: -1, why: 'not_safe_root'};
        _chipRmBtns()[0].click();
        await new Promise(r => setTimeout(r, 400));
    }
    for (let i = 0; i < 6 && chips() > 0; i++) {
        if (rootOnly && !_safeRoot()) return {chips: chips(), composer: -1, why: 'not_safe_root'};
        const btn = [..._form.querySelectorAll('button,[role=button]')].find(
            b => /在文本(?:字段|框)中显示|Show in text (?:field|box)/i.test(b.getAttribute('aria-label') || b.innerText || ''));
        if (!btn) break;
        btn.click();
        await new Promise(r => setTimeout(r, 1500));
        const cr1 = await _clearComposer(el, rootOnly);
        if (cr1 === 'not_safe_root')
            return {chips: chips(), composer: -1, why: 'not_safe_root'};
        if (cr1 !== 'ok')
            return {chips: chips(), composer: _logical().trim().length, why: 'composer_clear_failed'};
    }
    const cr2 = await _clearComposer(el, rootOnly);
    if (cr2 === 'not_safe_root')
        return {chips: chips(), composer: -1, why: 'not_safe_root'};
    if (cr2 !== 'ok')
        return {chips: chips(), composer: _logical().trim().length, why: 'composer_clear_failed'};
    return {chips: chips(), composer: _logical().trim().length};
"""


# ---------------------------------------------------------------- 上传附件
#
# 上传件和「超长粘贴自动转的附件卡片」是**两套 UI**：chips() 那套认的是
# 「在文本字段中显示」的卡片，数上传件一律是 0。别把两者混用。
#
# 锚点用每张卡片上的移除按钮：aria-label 形如「移除文件1：a.png」
# （英文界面是 Remove file 1: ...）。这是定位优先级①的 a11y name；
# 卡片本身只有 tailwind 生成的 class，改版必变，不能用。
# 2026-10-10 实测非图片文档改成「移除 a.docx」（空格 + 文件名、无引号），图片仍为「移除“a.png”」。
# 2026-12-09 统一用 _parseUpBtn() 同时驱动识别、计数、回读与删除：
# ① 显式排除中英文粘贴文本卡片按钮；② 引号严格成对剥离，不误吃「移除 “三联体”...pdf」文件名自带的开头引号；
# ③ 无引号形式放宽扩展名长度，无扩展名文件（如 Makefile）用卡片自身可见文本行二次确认，防误点无关控件。
_UPLOADS_JS = """
    const _upComposer = """ + _COMPOSER + """;
    const _upForm = _upComposer && _upComposer.closest('form');
    const _upCardLines = b => ((b.parentElement && b.parentElement.innerText) || '')
        .split(/\\r?\\n/).map(s => s.trim()).filter(Boolean);
    const _parseUpBtn = b => {
        const lbl = (b.getAttribute('aria-label') || '').trim();
        if (!lbl || /^(移除粘贴的文本附件|Remove pasted text(?: attachment)?)$/i.test(lbl)) return null;
        let m = lbl.match(/^(?:移除文件|Remove file)\\s*\\d*\\s*[:：]\\s*(.+)$/);
        if (m) return m[1].trim() || null;
        m = lbl.match(/^移除“(.+)”$/) || lbl.match(/^移除"(.+)"$/);
        if (m) return m[1];
        m = lbl.match(/^Remove\\s+“(.+)”$/) || lbl.match(/^Remove\\s+"(.+)"$/);
        if (m) {
            const raw = lbl.replace(/^Remove\\s+/, '');
            return _upCardLines(b).includes(raw) ? raw : m[1];
        }
        m = lbl.match(/^(?:移除|Remove) (.+)$/);
        if (m) {
            const name = m[1];
            if (/\\.[A-Za-z0-9][A-Za-z0-9_-]{0,15}$/.test(name) || _upCardLines(b).includes(name))
                return name;
        }
        return null;
    };
    const _upEntries = () => (_upForm ? [..._upForm.querySelectorAll('button,[role=button]')] : [])
        .map(b => [b, _parseUpBtn(b)]).filter(x => x[1] !== null);
    const _upBtns = () => _upEntries().map(x => x[0]);
    const _upNames = () => _upEntries().map(x => x[1]);
    // 注意：卡片里那个转圈**不能**当就绪判据。实测它在上传完成之后才出现
    // （卡片先转圈消失 →3s→ 又回来），而且长期不消失；带着它按发送照样能发出去
    // （实测 1s 拿到 URL）。它是上传完成后的二次处理指示，不是「还没传完」。
"""

# 续聊页会保留另一份隐藏 form；首页 form 内也有 4 个 file input（拍照/照片视频/照片/通用附件）。
# 只取实际 composer 所属 form 中未禁用的框，优先通用附件框（附加文件 / accept 为空），
# 多文件请求强制要求 multiple；非图片绝不退回 image/* 框。
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
_IMAGE_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _file_input_js(need_multiple=False, images_only=False, required_exts=None):
    req_multi = "true" if need_multiple else "false"
    if required_exts is not None:
        exts = sorted({e.lower() for e in required_exts})
        all_img = bool(exts) and all(e in _IMAGE_MIME_BY_EXT for e in exts)
        req_pairs = [[e, _IMAGE_MIME_BY_EXT[e]] for e in exts] if all_img else []
    else:
        all_img = bool(images_only)
        req_pairs = [["", "image/*"]] if all_img else []
    img_only = "true" if all_img else "false"
    pairs_js = json.dumps(req_pairs, ensure_ascii=False)
    return """(() => {
    const composer = """ + _COMPOSER + """;
    const form = composer && composer.closest('form');
    if (!form) return null;
    const isGeneric = i => {
        const a = (i.accept || '').trim();
        return !a || a.split(',').some(t => t.trim() === '*/*');
    };
    const reqPairs = """ + pairs_js + """;
    const acceptsAllImages = i => {
        if (!""" + img_only + """) return false;
        const toks = (i.accept || '').split(',').map(t => t.trim().toLowerCase()).filter(Boolean);
        if (!toks.length) return true;
        return reqPairs.every(([ext, mime]) =>
            toks.includes('image/*') || toks.includes(mime) || (ext && toks.includes(ext))
        );
    };
    const isAttachLabel = i => /^(附加文件|Attach files?)$/i.test((i.getAttribute('aria-label') || '').trim());
    // 先按本次具体文件类型和 multiple 过滤，绝不让不兼容 accept 的输入框凭标签抢占。
    const compat = [...form.querySelectorAll('input[type=file]')]
        .filter(i => !i.disabled && (!""" + req_multi + """ || i.multiple)
                  && (isGeneric(i) || acceptsAllImages(i)));
    if (!compat.length) return null;
    return compat.find(i => isGeneric(i) && isAttachLabel(i))
        || compat.find(isGeneric)
        || compat.find(isAttachLabel)
        || compat[0];
})()"""


_FILE_INPUT = _file_input_js(False, False)

MAX_ATTACHMENTS = 10          # ChatGPT 单条消息的上限，先拦住免得白等一场


def _name_matches(expected_name, actual_name):
    if actual_name == expected_name:
        return True
    p = Path(expected_name)
    if not p.suffix:
        pat = re.escape(expected_name) + r"(?:\s*\(\d+\))+"
        return re.fullmatch(pat, actual_name) is not None
    stem, suffix = p.stem, p.suffix
    if suffix.lower() in _IMAGE_EXTS:
        # 2026-12-09 实测 ChatGPT 上传完成阶段可能把 PNG/JPEG 转码为 .webp 并附加同名编号 (N)
        ap = Path(actual_name)
        if ap.suffix.lower() in _IMAGE_EXTS:
            pat = re.escape(stem) + r"(?:\s*\(\d+\))*"
            return re.fullmatch(pat, ap.stem) is not None
        return False
    pat = re.escape(stem) + r"(?:\s*\(\d+\))+" + re.escape(suffix)
    return re.fullmatch(pat, actual_name) is not None


def _match_upload_names(paths, got):
    """完整 basename 一对一配对校验：精确匹配优先，剩余候选做顺序无关的二分图匹配。"""
    pool = list(got)
    unmatched = []
    for p in paths:
        want = Path(p).name
        idx = next((i for i, g in enumerate(pool) if g == want), None)
        if idx is not None:
            pool.pop(idx)
        else:
            unmatched.append(want)
    if not unmatched:
        return [], pool
    adj = [[j for j, g in enumerate(pool) if _name_matches(want, g)] for want in unmatched]
    match_r = [-1] * len(pool)

    def _dfs(u, seen):
        for v in adj[u]:
            if seen[v]:
                continue
            seen[v] = True
            if match_r[v] == -1 or _dfs(match_r[v], seen):
                match_r[v] = u
                return True
        return False

    matched_l = set()
    for u in range(len(unmatched)):
        if _dfs(u, [False] * len(pool)):
            matched_l.add(u)
    missing = [want for i, want in enumerate(unmatched) if i not in matched_l]
    extra = [g for j, g in enumerate(pool) if match_r[j] == -1]
    return missing, extra


def verify_uploads(page, paths):
    """发送前只读复验：确认页面上传件集合与本轮期望一一对应（含零附件校验）。"""
    guard_host(page)
    got = upload_names(page)
    missing, extra = _match_upload_names(paths, got)
    if missing or extra:
        raise UploadMismatch(f"上传件对不上：缺 {missing}，多余 {extra}（页面上是 {got}）")
    return got


def count_uploads(page):
    return page.evaluate("(() => {" + _UPLOADS_JS + " return _upBtns().length; })()", timeout=20)


def upload_names(page):
    return page.evaluate("(() => {" + _UPLOADS_JS + " return _upNames(); })()", timeout=20) or []


def _upload_probe(page, finder_js):
    """只读诊断：检查当前上传框状态与表单内上传活动迹象。"""
    return page.evaluate("(() => {" + _UPLOADS_JS + """
        const el = (""" + finder_js + """);
        const act = _upForm ? _upForm.querySelectorAll(
            '[role=progressbar], svg.animate-spin, img[src^="blob:"], img[src*="backend-api/estuary"], img[src*="oaiusercontent"]'
        ).length : 0;
        return {
            cards: _upBtns().length,
            has_activity: act > 0,
            activity_nodes: act,
            input: el ? {
                aria: el.getAttribute('aria-label') || '',
                accept: el.accept || '',
                multiple: !!el.multiple,
                disabled: !!el.disabled,
                files_len: el.files ? el.files.length : -1,
            } : null,
        };
    })()""", timeout=20)


def drop_uploads(page, timeout=30, root_only=False):
    """清掉输入框里遗留的上传件。返回清完之后还剩几个。

    和遗留附件卡片同样的道理：留着不清就会把上一个作业的文件一起发出去，
    而且还返回成功。这里只点每张卡片自己的移除键，不碰别的控件。
    root_only=True 时每次点击前同步复核仍处于安全根首页，页面变成对话或生成中立即中止。
    """
    guard_host(page)
    res = page.call_fn(_UPLOADS_JS + _MESSAGES_JS + _SAFE_ROOT_JS + """
        const rootOnly = !!(ARG && ARG.root_only);
        for (let i = 0; i < 12 && _upBtns().length; i++) {
            if (rootOnly && !_safeRoot()) return {aborted: true, left: _upBtns().length};
            _upBtns()[0].click();
            await new Promise(r => setTimeout(r, 400));
        }
        return {aborted: false, left: _upBtns().length};
    """, {"root_only": bool(root_only)}, timeout=timeout)
    if isinstance(res, dict):
        if res.get("aborted"):
            raise CdpError("页面已不是可安全清理的未发首页，保留现场，未清理")
        return res.get("left", 0)
    return res


def attach_files(page, paths, timeout=180):
    """把本地文件传进输入框，确认全部就位后才返回。

    走 DOM.setFileInputFiles 而不是点「添加文件」——那会弹原生文件选择框，
    CDP 够不着，一弹就把整条自动化堵死。

    上传是异步的：塞进去之后卡片要等服务端回执才出现（实测数秒）。
    所以只认「卡片数正好 +N 且连续两次读数一致」，不用固定 sleep。
    发送按钮不能当就绪信号——它在上传开始前就是可用的（实测 t=1s 即 True）。

    就绪判据只有两条：卡片数正好 +N 且连续两次稳定，加上文件名一对一对得上。
    若首传满 15s 仍零卡片且表单内零上传活动迹象，按用户策略清空 input.value 后重投 1 次。
    """
    if len(paths) > MAX_ATTACHMENTS:
        raise CdpError(f"一次最多 {MAX_ATTACHMENTS} 个附件，给了 {len(paths)} 个")
    guard_host(page)
    left = drop_uploads(page)
    if left:
        raise CdpError(f"输入框里有清不掉的遗留上传件（{left} 个），"
                       "拒绝在脏页面上提交——否则会把别人的文件一起发出去")
    want = len(paths)
    exts = [Path(p).suffix.lower() for p in paths]
    images_only = bool(exts) and all(e in _IMAGE_EXTS for e in exts)
    finder = _file_input_js(need_multiple=want > 1, images_only=images_only, required_exts=exts)
    _wait(page, "!!" + finder, "文件输入框就绪", min(30, timeout))
    guard_host(page)
    base_probe = _upload_probe(page, finder) or {}
    sel_info = base_probe.get("input")
    base_act = base_probe.get("activity_nodes", 0)
    page.set_file_input(finder, paths)

    started = time.monotonic()
    deadline = started + timeout
    stable = last = max_seen = 0
    first_card_s = None
    retried = False
    diag_15s = None
    while time.monotonic() < deadline:
        time.sleep(1)
        n = count_uploads(page)
        if n > max_seen:
            max_seen = n
        if n > 0 and first_card_s is None:
            first_card_s = round(time.monotonic() - started, 1)
        stable = stable + 1 if n == last else 0
        last = n
        if n >= want and stable >= 2:
            break
        if diag_15s is None and (time.monotonic() - started) >= 15:
            try:
                diag_15s = _upload_probe(page, finder)
            except (CdpError, OSError):
                diag_15s = {"probe_failed": True}
            if (not retried and max_seen == 0 and n == 0
                    and not diag_15s.get("probe_failed")
                    and diag_15s.get("activity_nodes", 0) <= base_act
                    and not diag_15s.get("cards")):
                guard_host(page)
                # 15s 当下若表单短暂卸载导致 input=None，等输入框回挂后再重新核对卡片与活动，
                # 防止首传卡片在第 16s 已出现仍盲目重投。
                if diag_15s.get("input") is None:
                    _wait(page, "!!" + finder, "文件输入框就绪", min(15, max(1, deadline - time.monotonic())))
                    diag_15s = _upload_probe(page, finder) or {"probe_failed": True}
                if (not diag_15s.get("probe_failed")
                        and diag_15s.get("input") is not None
                        and not diag_15s.get("cards")
                        and diag_15s.get("activity_nodes", 0) <= base_act
                        and count_uploads(page) == 0):
                    cleared = page.evaluate(
                        "(() => { const el = (" + finder + "); if (!el) return false; el.value = ''; return el.files.length === 0; })()",
                        timeout=15,
                    )
                    if cleared and count_uploads(page) == 0:
                        guard_host(page)
                        page.set_file_input(finder, paths)
                        retried = True
    else:
        raise CdpError(
            f"等待超时（{timeout}s）：上传件只就位 {last}/{want} 个"
            f"（input={sel_info}, retried={retried}, max_seen={max_seen}, "
            f"first_card_s={first_card_s}, diag15={diag_15s}）"
        )
    if last != want:
        raise CdpError(f"上传件数量对不上：就位 {last} 个，期望 {want} 个")

    got = verify_uploads(page, paths)
    return {"count": last, "names": got}


def count_chips(page):
    return page.evaluate("(() => {" + _CHIPS_JS + " return chips(); })()", timeout=20)


def drop_chips(page, root_only=False):
    """清掉输入框里遗留的附件。返回清完之后还剩几个。"""
    guard_host(page)
    state = page.call_fn(_DROP_CHIPS_JS, {"root_only": bool(root_only)}, timeout=60)
    if state.get("why") == "not_safe_root":
        raise CdpError("页面已不是可安全清理的未发首页，保留现场，未清理")
    if state.get("why") == "composer_clear_failed":
        raise CdpError("输入框清空失败，保留残留内容；未粘贴、未发送")
    return state


def inspect_draft_state(page):
    """只读未发送现场；正文只返回摘要，不把它再存一份到作业元数据。"""
    guard_host(page)
    state = page.evaluate("(() => {" + _TEXT_JS + _CHIPS_JS + _UPLOADS_JS + _MESSAGES_JS + """
        const r = _composer && _composer.getBoundingClientRect();
        return {root_path: location.pathname === '/',
                has_composer: !!r && r.width > 0 && r.height > 0,
                messages: _messageCount(),
                generating: !!(""" + _STOP_BTN + """),
                text: _logical().trim(), chips: chips(), uploads: _upNames()};
    })()""")
    text = state.pop("text")
    state["text_len"] = len(text)
    state["text_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return state


def safe_root_draft(state):
    return (state["root_path"] and state["has_composer"]
            and not state["messages"] and not state["generating"])


def blank_draft(state):
    return (safe_root_draft(state) and not state["text_len"]
            and not state["chips"] and not state["uploads"])


_HANDOFF_DRAFT_HEAD_RE = re.compile(r"^\s*#\s*Handoff\s+(hf_\d{8}_[0-9a-z]{6})\b")
_HANDOFF_DRAFT_TS_RE = re.compile(r"^\s*#\s*Handoff\s+(hf_\d{8}_[0-9a-z]{6})\s*·\s*\d{4}-\d{2}-\d{2}\b")


def handoff_draft_id(page):
    """确认未发送首页草稿确属 cgh 自身的交接模板草稿；否则返回 None。

    2026-11-26 实测 ChatGPT 通过 IndexedDB 把未发送首页草稿跨标签页自动恢复到新开的
    https://chatgpt.com/；在新页清空同步草稿不会修改已打开旧页的编辑器内容。
    仅放行纯文本、无上传件、无粘贴附件且首行匹配 `# Handoff hf_YYYYMMDD_xxxxxx`
    （附时间戳或同作业哨兵）的交接草稿，绝不误清用户个人草稿。
    """
    guard_host(page)
    info = page.evaluate("(() => {" + _TEXT_JS + _CHIPS_JS + _UPLOADS_JS + _MESSAGES_JS + """
        const r = _composer && _composer.getBoundingClientRect();
        return {root_path: location.pathname === '/',
                has_composer: !!r && r.width > 0 && r.height > 0,
                messages: _messageCount(),
                generating: !!(""" + _STOP_BTN + """),
                chips: chips(),
                uploads: _upBtns().length,
                text: _logical().trim()};
    })()""")
    if (not info["root_path"] or not info["has_composer"] or info["messages"]
            or info["generating"] or info["chips"] or info["uploads"]):
        return None
    text = info["text"]
    m = _HANDOFF_DRAFT_HEAD_RE.match(text)
    if not m:
        return None
    jid = m.group(1)
    if _HANDOFF_DRAFT_TS_RE.match(text) or f"CGH_RESULT_{jid}" in text:
        return jid
    return None


def reuse_pending_chat(pending, timeout=PAGE_TIMEOUT):
    """仅恢复本作业的未发首页。存在但不可核验的页必须停下，不能换一页掩盖失败。"""
    target_id = pending["target_id"]
    if not cdp.target_exists(target_id):
        return None, None
    page = None
    try:
        page = cdp.attach(target_id)
        guard_host(page)
        _wait(page, "!!" + _COMPOSER + "",
              "输入框就绪", timeout)
        state = inspect_draft_state(page)
        safe = state["root_path"] and state["has_composer"] and not state["messages"] and not state["generating"]
        if not safe or not (blank_draft(state) or state == pending.get("snapshot")):
            raise CdpError(f"待确认页面 {target_id} 已改变或无法核验，保留现场；未清理、未另开页面")
        return page, target_id
    except Exception:
        if page:
            page.close()
        raise


def clear_verified_draft(page):
    """调用方已经核验归属；每步删除前与循环内部均同步复核仍为安全未发首页，绝不清理已进入对话或生成中的页面。"""
    def _require_safe_root():
        guard_host(page)
        if not safe_root_draft(inspect_draft_state(page)):
            raise CdpError("页面已不是可安全清理的未发首页，保留现场，未清理")

    _require_safe_root()
    if drop_uploads(page, root_only=True):
        raise CdpError("已核验草稿的上传件未清空，已停止")
    _require_safe_root()
    if drop_chips(page, root_only=True).get("chips"):
        raise CdpError("已核验草稿的文本附件未清空，已停止")
    _require_safe_root()
    _paste(page, "", clear=True, root_only=True)
    if not blank_draft(inspect_draft_state(page)):
        raise CdpError("已核验草稿未完全清空，已停止")


def cleanup_empty_chat(target_id, page=None):
    """仅供自检回收自己新建的页；不确定或非空就保留，并回查关闭结果。"""
    attached = None
    try:
        if not cdp.target_exists(target_id):
            return {"closed": True, "reason": "页面已不存在"}
        if page is None:
            page = attached = cdp.attach(target_id)
        if not blank_draft(inspect_draft_state(page)) or not check_login(page):
            return {"closed": False, "reason": "页面非空或不是可识别的已登录首页"}
        cdp.close_target(target_id)
        deadline = time.monotonic() + 2
        while cdp.target_exists(target_id) and time.monotonic() < deadline:
            time.sleep(0.1)       # Target.closeTarget 的回复早于 /json/list 移除
        closed = not cdp.target_exists(target_id)
        return {"closed": closed, "reason": None if closed else "关闭后页面仍存在"}
    except (CdpError, OSError) as e:
        return {"closed": False, "reason": str(e)}
    finally:
        if attached:
            attached.close()


def _paste(page, text, clear, budget=20000, timeout=90, root_only=False):
    guard_host(page)
    got = page.call_fn(_PASTE_JS, {"text": text, "clear": clear, "budget": budget, "root_only": bool(root_only)},
                       timeout=timeout)
    if not got.get("ok"):
        if got.get("why") == "not_safe_root":
            raise CdpError("页面已不是可安全清理的未发首页，保留现场，未清理")
        if got.get("why") == "composer_clear_failed":
            raise CdpError("输入框清空失败，保留残留内容；未粘贴、未发送")
        raise CdpError(f"正文注入失败：{got.get('why')}")
    if got.get("msgs_delta"):
        raise CdpError(
            f"正文注入过程中冒出了 {got['msgs_delta']} 条新消息，疑似提前发送，已停止")
    return got


def inject(page, text, tail=None):
    """走 paste 事件写入 composer。

    绝不能用键盘输入：ChatGPT 的 composer 是 Enter 发送，多行正文会在第一个换行处
    把半截内容发出去，然后继续往下敲、继续发。

    **超过约 8000~10000 字的粘贴，ChatGPT 会自动转成附件**（输入框里出现
    「在文本字段中显示」的 chip，innerText 为空）。这是正常路径不是失败 ——
    2026-08-21 有两个真实作业（727KB / 144KB 正文）就是被旧代码的
    「注入 0 vs 期望 406929」判死的。走附件时把 tail（输出格式要求）另贴一段进输入框，
    免得格式指令一起沉进附件里。

    不预判阈值、只看实际落地形态：阈值是 ChatGPT 定的，哪天改了这里照样能走。

    ⚠️ 附件会**累加**且 selectAll+delete 清不掉（实测）。所以粘贴前必须先清干净，
    粘贴后只认「附件数正好 +1」—— 只看「有没有 chip」的话，上一个作业遗留的附件
    会被当成本次的，下一个作业带着别人的上下文发出去还返回成功。
    这种静默发错上下文比直接报错严重得多。
    """
    require_idle(page)
    text = text.strip()
    left = drop_chips(page)
    if left.get("chips"):
        raise CdpError(f"输入框里有清不掉的遗留附件（{left['chips']} 个），"
                       "拒绝在脏页面上提交——否则会把别人的上下文一起发出去")

    got = _paste(page, text, clear=True)
    want = len(text)
    added = got["chips_after"] - got["chips_before"]

    if abs(got["len"] - want) <= max(8, want * 0.002):
        if added:
            raise CdpError(f"正文按内联进去了，但同时多出 {added} 个附件，形态不干净")
        got["mode"] = "inline"
        return got

    if added == 1 and got["len"] == 0:
        got["mode"] = "attachment"
        got["requested_chars"] = want      # 只是"投进去多少"，不等于"附件里验到多少"
        if tail:
            t = _paste(page, tail, clear=False, budget=8000)
            if t["len"] < max(8, len(tail.strip()) * 0.5):
                raise CdpError(f"附件已就位，但输出格式要求没贴进输入框（落入 {t['len']} 字）")
            if t["chips_after"] != got["chips_after"]:
                raise CdpError(f"贴输出格式要求之后附件数变了"
                               f"（{got['chips_after']} → {t['chips_after']}），已停止")
            got["len"] = t["len"]
            got["send_enabled"] = t["send_enabled"]
            got["tail_inline"] = True
        if not got.get("send_enabled"):
            # 2026-11-26 实测新版粘贴文本附件会异步上传到服务端（实测约 11s），
            # 上传期间卡片仅暴露「移除粘贴的文本附件」且发送按钮禁用；等发送可用并复核卡片仍在。
            _wait(page, f"(() => {{ const b = {_SEND_BTN}; return !!b && !b.disabled; }})()",
                  "文本附件上传就绪（发送按钮可用）", timeout=PAGE_TIMEOUT)
            if count_chips(page) != got["chips_after"]:
                raise CdpError(f"文本附件等待就绪期间数量变化（期望 {got['chips_after']}），已停止")
            got["send_enabled"] = True
        return got

    raise CdpError(f"正文注入形态不对：落入 {got['len']} 字 / 期望 {want} 字，"
                   f"附件数 {got['chips_before']} → {got['chips_after']}"
                   f"（内联和附件两条路都没走通）")


class SendNotTaken(CdpError):
    """尚未点击，或点击后确证未发送；页面就绪后可重试。"""


def send(page, confirm=12, expected_uploads=None):
    """点发送，并确认它真的生效了。

    只点不验的代价：2026-08-26 一个 Pro 档作业带附件提交，点击没落到实处，
    然后只能干等 URL 超时，最后报 send_unknown——事后人工去翻标签页才确认
    「0 条消息、草稿还在」，也就是压根没发。那次白等 60 秒还留下个要人工裁决的作业。

    发送生效的**本地**信号是输入框被清空（比 URL 变化早得多，也不受
    Pro 档长思考影响）。清空了就认；到点还原样不动，那就是确证没发出去。

    ⚠️ 重试那一下必须重新定位元素，**绝不能照着缓存坐标再点**：
    发送成功后按钮会**原地变成 stop**。拿旧坐标补一刀，点到的就是 stop，
    等于自己把刚发出去的生成掐断，而且看起来像「发送失败」。
    所以下面每一个「已发出去」的证据里都包含 stop 按钮的出现，
    只有全部证据都不成立、且 send 按钮还在，才允许换一种方式再点一次。
    """
    _SENT_JS = "(() => {" + _MESSAGES_JS + _CHIPS_JS + _UPLOADS_JS + """
        const el = """ + _COMPOSER + """;
        const send = """ + _SEND_BTN + """;
        return JSON.stringify({
            len: el ? el.innerText.trim().length : -1,
            chips: chips(),
            uploads: _upBtns().length,
            users: _messages('user').length,
            url: location.pathname,
            stop: !!(""" + _STOP_BTN + """),
            send: !!send,
            enabled: !!send && !send.disabled});
    })()"""

    def _has_payload(st):
        return st["len"] > 0 or st["chips"] > 0 or st["uploads"] > 0

    # 判据一律跟点击前的基线比，不能用绝对值：续聊时 URL 本来就是 /c/...、
    # 本来就有用户消息，用绝对判据的话点击之前就"已发送"，校验形同虚设。
    try:
        base = json.loads(page.evaluate(_SENT_JS, timeout=20))
        # 附件卡片已出现后，发送按钮仍可能短暂禁用；首次点击前等它就绪，避免重传循环。
        deadline = time.monotonic() + PAGE_TIMEOUT
        while (base["send"] and not base["enabled"] and not base["stop"]
               and _has_payload(base) and time.monotonic() < deadline):
            time.sleep(0.25)
            base = json.loads(page.evaluate(_SENT_JS, timeout=20))
    except (CdpError, OSError) as e:
        raise SendNotTaken(f"发送前读取页面状态失败；未点击发送：{e}") from e
    if base["stop"] or not base["enabled"] or not _has_payload(base):
        raise SendNotTaken("发送前仍在生成或找不到发送控件；未点击发送")

    def _verify_names(got):
        if expected_uploads is None:
            return
        missing, extra = _match_upload_names(expected_uploads, got)
        if missing or extra:
            raise SendNotTaken(
                f"发送前附件复验失败，未点击发送：上传件对不上：缺 {missing}，多余 {extra}（页面上是 {got}）"
            )

    def _verify_before_click():
        if expected_uploads is None:
            return
        try:
            verify_uploads(page, expected_uploads)
        except (CdpError, OSError) as e:
            raise SendNotTaken(f"发送前附件复验失败，未点击发送：{e}") from e

    def _sent(st):
        # 任意一条成立就说明这一发已经出去了，绝不能再点。
        # 前几条是持久信号（发出去之后一直成立），后两条是瞬时的，
        # 极速档三秒就生成完、stop 会变回 send，所以不能只靠它们。
        return ((base["len"] > 0 and st["len"] == 0)
                or (base["chips"] > 0 and st["chips"] < base["chips"])
                or (base["uploads"] > 0 and st["uploads"] < base["uploads"])
                or st["url"] != base["url"]
                or st["users"] > base["users"]
                or (st["stop"] and not base["stop"])
                or (base["send"] and not st["send"]))
    # 先等按钮可命中，再在同一次 JS 原子快照里同时读取可见性、按钮坐标与当前上传件名，
    # 消除 hit_point 与 verify_uploads 之间的窗口；此时尚未派发任何点击，异常均属 SendNotTaken。
    try:
        page.wait_hittable(_SEND_BTN, "发送按钮")
        guard_host(page)
        snap = page.evaluate("(() => {" + _UPLOADS_JS + """
            const vis = document.visibilityState;
            const el = (""" + _SEND_BTN + """);
            let box = null;
            if (el) {
                const r = el.getBoundingClientRect();
                if (r.width && r.height) {
                    const x = r.left + r.width / 2, y = r.top + r.height / 2;
                    const top = (x >= 0 && y >= 0 && x < innerWidth && y < innerHeight)
                        ? document.elementFromPoint(x, y) : null;
                    if (top && (top === el || el.contains(top))) box = {x, y};
                }
            }
            return {vis, box, uploads: _upNames()};
        })()""", timeout=20)
    except (CdpError, OSError) as e:
        raise SendNotTaken(f"发送前检查按钮与附件失败；未点击发送：{e}") from e
    _verify_names(snap.get("uploads") or [])
    if snap.get("vis") == "hidden":
        page.evaluate(f"(() => {{ const el = ({_SEND_BTN}); "
                      f"return el ? {page._JS_CLICK}(el) : false; }})()")
    elif snap.get("box"):
        page.click_point(snap["box"]["x"], snap["box"]["y"])
    else:
        raise SendNotTaken("发送按钮在点击前不可命中；未点击发送")

    def _wait(sec):
        end = time.time() + sec
        st = None
        while time.time() < end:
            time.sleep(0.5)
            st = json.loads(page.evaluate(_SENT_JS, timeout=20))
            if _sent(st):
                return True, st
        return False, st

    ok, st = _wait(confirm)
    if ok:
        return

    # 到这里全部证据都不成立：输入框/附件没动、没有新消息、URL 没变、
    # 没有 stop 按钮、send 按钮还在。也就是确证什么都没发生，补一刀是安全的。
    #
    # 残余竞态：这几条都是渲染层现象，请求已经发出但 DOM 还没更新的那一小段
    # 里会误判成「没发」。实测 DOM 在 0.5s 内就更新（输入框清空、stop 出现、
    # URL 变 /c/WEB:），这里等 12s 才动手，留了二十多倍余量。
    # Resource Timing 记不到这个请求（实测发送前后条目数不变），要做到真正
    # 无竞态得订阅 CDP 的 Network 事件——那要改传输层，暂未做。
    #
    # 补刀前再看最后一眼：把「最后一次轮询」到「点击」之间的空隙也收掉。
    final = json.loads(page.evaluate(_SENT_JS, timeout=20))
    if _sent(final):
        return
    # 补点前再次确认当前上传件集合与本轮期望一致；此时确证首点未发出。
    _verify_before_click()
    # 换页内事件派发——坐标点击在后台标签页上偶尔会丢。
    # 2026-11-26 新版发送按钮改为 <button type="submit"> + <form onSubmit>：
    # 先补齐指针前置事件，submit 按钮走原生 b.click() 以同时尊重 React onClick 守卫
    # 并触发标准 SubmitEvent；非 submit 按钮继续沿用 _JS_CLICK。
    # 这里用选择器当场重新定位，绝不用之前那次的坐标（那个位置现在可能是 stop）。
    page.evaluate("(() => { const b = " + _SEND_BTN + """;
        if (!b) return false;
        if (b.type === 'submit') {
            const r = b.getBoundingClientRect();
            const o = {bubbles: true, cancelable: true, composed: true,
                       clientX: r.left + r.width / 2, clientY: r.top + r.height / 2,
                       button: 0, pointerId: 1, pointerType: 'mouse', isPrimary: true};
            b.dispatchEvent(new PointerEvent('pointerdown', {...o, buttons: 1}));
            b.dispatchEvent(new MouseEvent('mousedown', {...o, buttons: 1}));
            b.dispatchEvent(new PointerEvent('pointerup', {...o, buttons: 0}));
            b.dispatchEvent(new MouseEvent('mouseup', {...o, buttons: 0}));
            b.click();
            return true;
        }
        return """ + cdp.Page._JS_CLICK + """(b);
    })()""", timeout=20)
    ok, st = _wait(confirm)
    if ok:
        return
    diag = ""
    try:
        hints = page.evaluate("""(() => {
            const visible = e => { const r = e.getBoundingClientRect(); return getComputedStyle(e).visibility !== 'hidden' && getComputedStyle(e).display !== 'none' && r.width > 0 && r.height > 0; };
            return [...document.querySelectorAll('[role="dialog"],[role="alertdialog"],[role="alert"]')]
                .filter(visible)
                .map(e => (e.innerText || '').replace(/\\s+/g, ' ').trim())
                .filter(Boolean)
                .slice(0, 2)
                .map(s => s.slice(0, 120));
        })()""", timeout=10)
        if hints:
            diag = f"；页面提示={hints}"
    except (CdpError, OSError):
        pass
    raise SendNotTaken(
        f"点了两次发送（坐标 + 页内派发），{confirm * 2}s 内输入框仍是 {st['len']} 字"
        f"（文本附件 {st['chips']}、上传件 {st['uploads']}、发送可用={st['enabled']}）、"
        f"没有新消息、没有 stop 按钮——确证没发出去{diag}")


CONV_URL_JS = """(() => {
  const m = location.pathname.match(/^\\/c\\/([^/]+)$/);
  if (!m) return null;
  let id;
  try { id = decodeURIComponent(m[1]); } catch (_) { return null; }
  return id && !/[:/]/.test(id) ? location.href : null;
})()"""


def is_temporary_conversation_url(url):
    path = urlsplit(url or "").path
    return path.startswith("/c/") and ":" in unquote(path[3:])


def is_conversation_url(url):
    parsed = urlsplit(url or "")
    ident = unquote(parsed.path[3:]) if parsed.path.startswith("/c/") else ""
    return (parsed.scheme == "https" and parsed.netloc in CHATGPT_HOSTS
            and bool(ident) and ":" not in ident and "/" not in ident)


def wait_conversation_url(page, timeout=60):
    """等服务端真 id。发送后会先短暂停在 /c/WEB:<临时id>，那个 URL 事后打不开。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        url = page.evaluate(CONV_URL_JS)
        if url:
            return url
        time.sleep(0.5)
    raise CdpError(f"等待对话 URL 超时（{timeout}s），当前 {page.url()}")


# ---------------------------------------------------------------- 读结果

_PROGRESS_JS = "(() => {" + _MESSAGES_JS + r"""
  const a = _messages('assistant');
  const u = _messages('user');
  const last = a[a.length - 1];
  const lastUser = u[u.length - 1];
  const reply = _lastReply();
  const t = _messageText(reply);
  const jobIds = text => [...text.matchAll(/CGH_RESULT_(hf_\d{8}_[a-z0-9]{6})\b[\s\S]*?CGH_END_\1\b/g)]
      .map(m => m[1]);
  const order = lastUser && last ? lastUser.compareDocumentPosition(last) : 0;
  // 附件卡片在正文前，首行编号只从用户正文气泡读取。
  const userText = _messageText(lastUser?.querySelector('[data-user-message-bubble]') || lastUser);
  // 长内联会折叠末尾；超长附件的内联说明也以同一 Handoff 标题开头。
  const heading = userText.match(/^\s*#?\s*Handoff\s+(hf_\d{8}_[a-z0-9]{6})\b/);
  return {
    url: location.href,
    generating: !!(""" + _STOP_BTN + """),
    // 2026-11-05 实测：正文停顿时仍是 in_progress，完成后才变 complete。
    // 复制代码按钮在生成中也存在，不能拿它当作回复已结束。
    reply_state: reply?.closest('[data-talvt-turn-state]')?.getAttribute('data-talvt-turn-state') || null,
    assistant_msgs: a.length,
    user_msgs: u.length,
    user_job_ids: heading ? [heading[1]] : jobIds(userText),
    assistant_job_ids: jobIds(t),
    assistant_after_user: !!(order & Node.DOCUMENT_POSITION_FOLLOWING)
        && !(order & Node.DOCUMENT_POSITION_DISCONNECTED) && !lastUser.contains(last),
    has_messages: a.length + u.length > 0,
    // 结构探针：这两个锚点是「页面还是我们认识的样子」的证据。
    // 没有它们时，stop-button 缺失只能说明「选择器可能变了」，不能推出「生成完了」。
    has_composer: !!""" + _COMPOSER + """,
    has_send_btn: !!(""" + _SEND_BTN + """),
    len: t.length,
    tail: t.slice(-1200),
  };
})()"""

_FULL_JS = "(() => {" + _MESSAGES_JS + """
  return _messageText(_lastReply());
})()"""


def count_assistant(page):
    return page.evaluate("(() => {" + _MESSAGES_JS + " return _messages('assistant').length; })()")


def wait_new_turn(page, job_id, timeout=90):
    """续聊场景下确认「这一发真的出去了」。

    新开会话可以靠 URL 从 / 变成 /c/<id> 来确认；续聊时 URL 压根不变，
    wait_conversation_url 会立刻返回，等于没检查。这里改看真实证据：
    已发送的最新用户消息含本作业标记，不能拿前轮的停止按钮当证据。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = read_progress(page)
        if job_id in st["user_job_ids"]:
            return st
        time.sleep(0.5)
    raise CdpError(f"发送后 {timeout}s 内没看到本作业 {job_id} 的用户消息")


def read_progress(page):
    return page.evaluate(_PROGRESS_JS)


def require_idle(page):
    guard_host(page)
    if read_progress(page)["generating"]:
        raise ConversationBusy("对话仍在生成，未清空或注入续聊正文；等待前轮完成后再提交")


def read_response(page):
    """在同一次求值中读回合证据和原文，避免两次读取之间切到另一轮。"""
    return page.evaluate("(() => { const progress = " + _PROGRESS_JS
                         + "; return {...progress, text: " + _FULL_JS + "}; })()", timeout=120)


def read_full(page):
    return page.evaluate(_FULL_JS, timeout=120)


_IMAGE_URL_JS = r"""
    const _imageURL = src => {
      try {
        const u = new URL(src, location.href);
        return (u.protocol === 'blob:' && u.origin === location.origin)
          || (u.origin === location.origin && /^\/backend-api\/(estuary|files)\//.test(u.pathname));
      } catch (_) { return false; }
    };
"""


def read_image_state(page, before=(), min_side=256, max_images=None):
    """在同一次求值中读取共享生成状态与助手图片，避免把参考图当成结果。"""
    guard_host(page)
    return page.call_fn("return (() => {" + _MESSAGES_JS + _IMAGE_URL_JS + """
      const progress = """ + _PROGRESS_JS + """;
      const excluded = new Set(ARG.before);
      _messages('user').forEach(m => m.querySelectorAll('img').forEach(i => excluded.add(i.src)));
      const candidates = new Map();
      const rank = i => i.complete
        ? (i.naturalWidth >= ARG.min && i.naturalHeight >= ARG.min ? 2 : 0) : 1;
      _messages('assistant').forEach(m => m.querySelectorAll('img').forEach(i => {
        const generated = _imageURL(i.src)
          && (!/^blob:/.test(i.src || '') || /^(已生成(图片|图像)|Generated image)/.test(i.alt || ''));
        if (!generated || excluded.has(i.src) || !_visible(i)) return;
        // 同 src 的灯箱/缩略图可共存，不能用尚未加载的副本覆盖完整图片。
        const old = candidates.get(i.src);
        if (!old || rank(i) > rank(old)) candidates.set(i.src, i);
      }));
      const usable = [...candidates.values()].filter(i => !i.complete || !i.naturalWidth
        || !i.naturalHeight || (i.naturalWidth >= ARG.min && i.naturalHeight >= ARG.min));
      const selected = ARG.max === null ? usable : usable.slice(0, ARG.max);
      const images = selected.flatMap((i, n) =>
        i.complete && i.naturalWidth >= ARG.min && i.naturalHeight >= ARG.min
          ? [{src: i.src, w: i.naturalWidth, h: i.naturalHeight, index: n + 1}] : []);
      return {...progress, images, images_available: usable.length,
        failed_images: selected.flatMap((i, n) => i.complete && (!i.naturalWidth || !i.naturalHeight)
          ? [{index: n + 1, error: 'image_load_failed', message: '页面图片加载失败'}] : []),
        pending_images: selected.filter(i => !i.complete).length};
    })();""", {"before": list(before), "min": min_side, "max": max_images})


def fetch_image(page, src):
    """仅在原 ChatGPT 页面内取图，不读取或持久化凭证。"""
    guard_host(page)
    return page.call_fn("return (async () => {" + _IMAGE_URL_JS + """
      const u = new URL(ARG.src, location.href);
      if (!_imageURL(ARG.src))
        return {ok: false, why: 'image_url_not_allowed'};
      const r = await fetch(u.href, {credentials: 'same-origin'});
      if (!r.ok) return {ok: false, why: 'http_' + r.status};
      const buf = new Uint8Array(await r.arrayBuffer());
      let s = ''; const chunk = 0x8000;
      for (let i = 0; i < buf.length; i += chunk)
        s += String.fromCharCode(...buf.subarray(i, i + chunk));
      return {ok: true, type: r.headers.get('content-type') || '', b64: btoa(s)};
    })();""", {"src": src}, timeout=180)


def save_failed_page(page, directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    errs = []
    try:
        snapshot = page.call('Accessibility.getFullAXTree', {})
        (directory / 'failed-snapshot.txt').write_text(
            json.dumps(snapshot, ensure_ascii=False, indent=2), encoding='utf-8')
    except (CdpError, OSError) as e:
        errs.append(f"failed-snapshot.txt: {e}")
    try:
        shot = page.call('Page.captureScreenshot', {'format': 'webp'})
        (directory / 'failed-page.webp').write_bytes(base64.b64decode(shot['data']))
    except (CdpError, OSError) as e:
        errs.append(f"failed-page.webp: {e}")
    if errs:
        raise CdpError("保存失败现场不完整：" + "；".join(errs))


def attach_or_open(page_id, conversation_url, timeout=PAGE_TIMEOUT, on_reopen=None):
    """优先复用 submit 时那个标签页；被关掉了就用 conversation_url 重开一个。"""
    if page_id and cdp.target_exists(page_id):
        page = None
        try:
            page = cdp.attach(page_id)
            guard_host(page)
            # 复用的标签页也要确认输入框在——它可能刚被导航走又回来，
            # 或者页面还在重建。不等就会在后面注入时撞上空的 composer。
            _wait(page, "!!" + _COMPOSER + "", "输入框就绪", timeout)
            return page, page_id, False
        except Exception:
            if page:
                page.close()
            raise                # target 还在：连接/UI 失败不能靠另开页面掩盖
    if not conversation_url:
        raise CdpError("既没有可用标签页，job.json 里也没有 conversation_url")
    if not is_conversation_url(conversation_url):
        raise CdpError("没有可用标签页，且会话 URL 不是正式地址；保留作业，未另开页面")
    page, target_id = cdp.open_page(conversation_url, timeout=timeout, on_created=on_reopen)
    try:
        guard_host(page)
        # 会话内容是异步渲染的。刚打开就读会拿到 0 条消息 + 无停止按钮，
        # 看起来跟「已完成但没输出」一模一样，会误判。
        _wait(page, "(() => {" + _MESSAGES_JS + " return _messageCount() > 0; })()",
              "会话消息渲染", timeout=timeout)
        _wait(page, "!!" + _COMPOSER + "", "输入框就绪", timeout=timeout)
    except Exception:
        page.close()          # 只断 WS，标签页留着给人看现场
        raise
    return page, target_id, True
