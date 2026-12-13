"""ChatGPT Web 编排 —— 把 v1 里散在 Skill 提示词里的二十来步浏览器操作固化成确定性流程。

每一步的做法都来自真实 handoff 的实测，逐处写在下面的注释里：
- 档位子菜单要先展开「显示高级选项」才暴露「推理强度」行
- 正文注入必须走 paste 事件；敲键盘会在换行处提前发送
- 发送后 URL 要等到服务端真 id，中间会短暂停在 /c/WEB:<临时id>
"""

import base64
import difflib
import hashlib
import json
import os
import re
import time
import unicodedata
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
# 2026-12-12 兼容扩充 GPT-6.3 / GPT-6.3 Astra（保留既有向后兼容项）。
EXPECTED_MODELS = [x.strip() for x in
                   os.environ.get("CGH_EXPECTED_MODEL",
                                  "默认,Default,最新,Latest,GPT-5.6 Sol,GPT-6,GPT-6.2 Astra,GPT-6.2 Sol,GPT-6.3,GPT-6.3 Astra").split(",")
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


class PreSendWrongPage(WrongPage):
    """首次点击发送前页面已离开白名单，未跨发送边界。"""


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
  // 与档位按钮一样，先限定在当前 composer 所属 form 内找发送按钮，再必要时回退全局。
  const visible = b => { const r = b.getBoundingClientRect(); return getComputedStyle(b).visibility !== 'hidden' && r.width > 0 && r.height > 0; };
  const isSendLbl = l => /^(?:发送|Send(?: prompt| message)?)$/i.test(l);
  const comp = """ + _COMPOSER + """;
  const form = comp && comp.closest && comp.closest('form');
  const findIn = root => {
    const named = [...root.querySelectorAll('button,[role="button"]')].find(b =>
      isSendLbl((b.getAttribute('aria-label') || '').trim()) && visible(b));
    return named || [...root.querySelectorAll('[data-testid="send-button"]')].find(b => {
      if (!visible(b)) return false;
      const lbl = (b.getAttribute('aria-label') || '').trim();
      return !lbl || isSendLbl(lbl);
    }) || null;
  };
  return (form ? findIn(form) : null) || findIn(document);
})()"""

_SEND_ENABLED_FN = r"""
    const _sendEnabled = b => {
        if (!b || b.disabled || b.getAttribute('aria-disabled') === 'true') return false;
        if (b.closest && b.closest('fieldset[disabled]')) return false;
        if (typeof b.matches === 'function') {
            try { if (b.matches(':disabled')) return false; } catch (_) {}
        }
        return true;
    };
"""

_STOP_BTN = """(() => {
  // Pro 的停止按钮可出现在 form 外；完成后隐藏表单又会残留旧按钮。
  const visible = b => { const r = b.getBoundingClientRect(); return getComputedStyle(b).visibility !== 'hidden' && r.width > 0 && r.height > 0; };
  const isStopLbl = l => /^(?:停止|停止生成|Stop(?: generating| response)?)$/i.test(l);
  const named = [...document.querySelectorAll('button,[role="button"]')].find(b =>
    isStopLbl((b.getAttribute('aria-label') || '').trim()) && visible(b));
  return named || [...document.querySelectorAll('[data-testid="stop-button"]')].find(b => {
    if (!visible(b)) return false;
    const lbl = (b.getAttribute('aria-label') || '').trim();
    return !lbl || isStopLbl(lbl);
  }) || null;
})()"""

_PICKER = (
    '[data-testid="composer-intelligence-picker-content"], '
    '[role="menu"]:has([data-model-picker-view], [data-model-picker-list], [data-model-picker-power-slider])'
)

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

def _recheck_host(page):
    host = page.host()
    if host not in CHATGPT_HOSTS:
        raise WrongPage(f"目标页 host={host}，不在白名单 {sorted(CHATGPT_HOSTS)}")
    return host


def guard_host(page):
    """硬约束 §6.2：任何交互前先确认 host，不匹配立即抛错，不试探。"""
    host = _recheck_host(page)
    page._allowed_hosts = sorted(CHATGPT_HOSTS)
    page._host_guard = lambda: _recheck_host(page)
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
    succeeded = False
    tracked_ids = {"ids": [], "leg_ids": []}
    _close_picker(page, verify=True)
    try:
        _open_picker(page)
        _merge_tracked(tracked_ids, _tracked_picker_ids(page))
        label = _effort_state(page)["label"]
        succeeded = True
        return label
    finally:
        if succeeded:
            _close_picker(page, verify=True, tracked_ids=tracked_ids)
        else:
            try:
                _close_picker(page, verify=False, tracked_ids=tracked_ids)
            except WrongPage:
                raise
            except (CdpError, OSError):
                pass


def list_effort_options(page):
    """枚举全部档位。会推动滑块，所以只在出错要报「实际有哪些档」时调。"""
    _, seen = _walk_efforts(page, [])
    return [{"label": x, "checked": None} for x in seen]


_PICKER_HELPERS_JS = r"""
  const _PICKER_TID = '[data-testid="composer-intelligence-picker-content"]';
  const _PICKER_SEL = """ + json.dumps(_PICKER) + r""";
  const _hasToken = (attr, tok) => !!tok && (attr || '').split(/\s+/).includes(tok);
  const _isVisibleNonInert = (e, allowClosedSelf=false, allowAriaHiddenSelf=false) => {
    let cur = e;
    while (cur && cur.nodeType === 1) {
      if (cur.hasAttribute('inert')) return false;
      if (!(cur === e && allowAriaHiddenSelf) && cur.getAttribute('aria-hidden') === 'true') return false;
      if (!(cur === e && allowClosedSelf) && cur.getAttribute('data-state') === 'closed') return false;
      const cs = getComputedStyle(cur);
      if (cs.display === 'none' || cs.visibility === 'hidden') return false;
      cur = cur.parentElement;
    }
    return true;
  };
  const _belongsToMenu = (root, el) => {
    if (!root || !el) return false;
    let cur = el;
    while (cur && cur.nodeType === 1) {
      if (cur === root) return true;
      if (cur !== root && (
        (typeof cur.matches === 'function' && cur.matches('[role="menu"]'))
        || cur.getAttribute('data-testid') === 'composer-intelligence-picker-content'
      )) {
        return false;
      }
      cur = cur.parentElement;
    }
    return false;
  };
  const _MENU_NODE_SEL = '[role="menu"], [data-testid="composer-intelligence-picker-content"]';
  const _CTRL_EL_SEL = [
    '[data-model-picker-list]',
    '[data-model-picker-power-slider]',
    '[role="slider"]',
    '[role="menuitemradio"][aria-checked="true"]',
    '[role="menuitemradio"][data-state="checked"]',
    '[role="menuitem"]',
  ].join(', ');
  const _isPickerCtrlEl = el => {
    const role = (el && el.getAttribute && el.getAttribute('role')) || '';
    if (!_isVisibleNonInert(el, false, role === 'slider')) return false;
    if (role === 'menuitem') {
      const al = (el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
      const txt = ((el.innerText || el.textContent || '')).replace(/\s+/g, ' ').trim();
      const combined = (al || txt);
      if (/^(?:能力|强度|Capability|Intensity|Effort)\b/i.test(combined)) return true;
      return el.getAttribute('aria-haspopup') === 'menu' && /^(?:较早模型|Legacy models)$/i.test(txt || al);
    }
    return true;
  };
  const _legMenuItems = g => g ? [...g.querySelectorAll('[role=menuitem][aria-haspopup="menu"]')]
    .filter(e => _belongsToMenu(g, e) && _isVisibleNonInert(e, true)
      && /^(?:较早模型|Legacy models)$/i.test((e.innerText || e.textContent || '').replace(/\s+/g, ' ').trim())) : [];
  const _ownedLegacySubsFor = (g, leg) => {
    if (!leg) return [];
    const subs = [];
    const subId = leg.getAttribute('aria-controls');
    if (subId) {
      for (const idTok of subId.split(/\s+/).filter(Boolean)) {
        const sub = document.getElementById(idTok);
        if (sub && sub !== g && !subs.includes(sub)) subs.push(sub);
      }
    }
    const legId = leg.id;
    if (legId) {
      for (const m of document.querySelectorAll('[role="menu"]')) {
        if (m !== g && _hasToken(m.getAttribute('aria-labelledby'), legId) && !subs.includes(m)) subs.push(m);
      }
    }
    return subs;
  };
  const _ownedLegacySubs = g => {
    const subs = [];
    for (const leg of _legMenuItems(g)) {
      for (const sub of _ownedLegacySubsFor(g, leg)) {
        if (!subs.includes(sub)) subs.push(sub);
      }
    }
    return subs;
  };
  const _hasDirectControls = m => [...m.querySelectorAll(_CTRL_EL_SEL)]
    .some(el => _belongsToMenu(m, el) && _isPickerCtrlEl(el));
  const _hasDirectViewMarker = m => {
    const viewNodes = [
      ...((m.matches && m.matches('[data-model-picker-view]')) ? [m] : []),
      ...m.querySelectorAll('[data-model-picker-view]'),
    ];
    return viewNodes.some(mk => (mk === m || (_belongsToMenu(m, mk) && _isVisibleNonInert(mk)))
      && ![...mk.querySelectorAll(_MENU_NODE_SEL)].some(sub => sub !== m && _isActiveMenu(sub)
        && (_hasDirectControls(sub) || sub.getAttribute('data-testid') === 'composer-intelligence-picker-content'
            || [...sub.querySelectorAll('[data-model-picker-view]')].some(vm => _belongsToMenu(sub, vm) && _isVisibleNonInert(vm)))));
  };
  const _hasDirectPickerMarker = m => _hasDirectControls(m) || _hasDirectViewMarker(m);
  const _hasOwnedPickerMarker = m => {
    if (m.getAttribute('data-testid') === 'composer-intelligence-picker-content') return true;
    return _hasDirectPickerMarker(m);
  };
  const _isActiveMenu = m => {
    if (!m || !_isVisibleNonInert(m)) return false;
    const st = m.getAttribute('data-state');
    if (st && st !== 'open') return false;
    const r = m.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const _ctrlMenus = () => [...document.querySelectorAll(_MENU_NODE_SEL)]
    .filter(m => _isActiveMenu(m) && _hasDirectPickerMarker(m));
  const _activePickers = () => {
    const ctrls = _ctrlMenus();
    const byTid = [...document.querySelectorAll(_PICKER_TID)].filter(_isActiveMenu);
    const shellsExcluded = byTid.filter(t => _hasDirectPickerMarker(t) || !ctrls.some(c => t !== c && t.contains(c)));
    const raw = [];
    for (const m of [...shellsExcluded, ...ctrls]) {
      if (!raw.includes(m)) raw.push(m);
    }
    const owned = new Set();
    for (const g of raw) {
      for (const sub of _ownedLegacySubs(g)) owned.add(sub);
    }
    return raw.filter(m => !owned.has(m));
  };
  const _activePicker = () => {
    const list = _activePickers();
    return list.length === 1 ? list[0] : null;
  };
"""

# 2026-08-28 改版：推理强度从「展开高级选项 → 点菜单项」变成了**一个 5 档滑块**，
# 只能用左右方向键推，点不动。同时「模型」不再折叠在高级选项里，直接是一组
# menuitemradio——注意 list_effort_options 以前正是靠 menuitemradio 取档位的，
# 现在那里装的是模型，照旧用会把模型名当成档位选项返回。
_SLIDER_CTRL = "(() => {\n" + _PICKER_HELPERS_JS + r"""
  const g = _activePicker();
  if (!g) return null;
  const ctrls = [...g.querySelectorAll('[role=menuitem]')]
    .filter(e => _belongsToMenu(g, e) && _isVisibleNonInert(e) && /^(能力|强度|Capability|Intensity|Effort)$/i.test(e.getAttribute('aria-label') || ''));
  return ctrls.length === 1 ? ctrls[0] : null;
})()"""

# 当前档位读 aria-describedby 指向的实时描述：「极高，第 4 项，共 5 项。」
# 比 aria-valuenow 可靠——序号到名字的映射是 ChatGPT 定的，我们不该自己硬编。
_EFFORT_STATE = "(() => {\n" + _PICKER_HELPERS_JS + r"""
  const g = _activePicker();
  if (!g) return null;
  const sliders = [...g.querySelectorAll('[role=slider]')].filter(e => _belongsToMenu(g, e) && _isVisibleNonInert(e, false, true));
  const ctrls = [...g.querySelectorAll('[role=menuitem]')]
    .filter(e => _belongsToMenu(g, e) && _isVisibleNonInert(e) && /^(能力|强度|Capability|Intensity|Effort)$/i.test(e.getAttribute('aria-label') || ''));
  if (sliders.length !== 1 || ctrls.length !== 1) return {now: null, min: null, max: null, label: null};
  const s = sliders[0], c = ctrls[0];
  const ids = (c.getAttribute('aria-describedby') || '').split(/\s+/);
  const txt = ids.map(i => (document.getElementById(i) || {}).innerText || '').join(' ');
  const m = txt.match(/^\s*([^，,]+)[，,]\s*第\s*(\d+)\s*项/)
         || txt.match(/^\s*([^,]+),\s*(?:item\s*)?(\d+)\s*of\s*(\d+)/i);
  return {now: +s.getAttribute('aria-valuenow'),
           min: +s.getAttribute('aria-valuemin'),
           max: +s.getAttribute('aria-valuemax'),
           label: m ? (m[1].trim() || null) : null};
})()"""

# Pro 档时这个开关显示「6 Pro」，其余档位显示档位名本身。
# 「最新」这个别名看不出实际跑的是哪个模型，这里是唯一的旁证，值得记一笔。
_MODEL_TOGGLE = "(() => {\n" + _PICKER_HELPERS_JS + r"""
  const g = _activePicker();
  if (!g) return null;
  const ts = [...g.querySelectorAll('[role=menuitem]')]
    .filter(e => _belongsToMenu(g, e) && _isVisibleNonInert(e) && /选择模型|Select model/i.test(e.getAttribute('aria-label') || ''));
  return ts.length === 1 ? ((ts[0].innerText || '').replace(/\s+/g, ' ').trim()) : null;
})()"""

_MODEL_RADIO_LABEL_JS = r"""
  const _radioLabel = x => {
    const lines = (x.innerText || '').split(/\r?\n/)
      .map(s => s.replace(/\s+/g, ' ').trim()).filter(Boolean);
    return lines[0] || null;
  };
"""

# 2026-12-09：模型菜单首项改为「默认」，不能在读不到 aria-checked=true 时回退取首项，
# 否则模型识别失效会被静默当成「默认」放过。必须恰好有一个选中项。
# 2026-12-13：同一项可能带副标题（如「将于 12月23日 下线」），只取首行主标签；
# 顶层未选中时若存在「较早模型 / Legacy models」，须通过 aria-controls / aria-labelledby
# 证明子菜单归属并回读唯一选中项；0 项或多项须区分「待展开」「未识别」与「UI 异常」。
_OWNED_LEGACY_SUBMENU_FN = _PICKER_HELPERS_JS + r"""
  const _legMenuItem = g => {
    const items = _legMenuItems(g);
    return items.length === 1 ? items[0] : null;
  };
  const _isSubmenuOpen = (leg, sub) => {
    if (!leg || !sub || !_isVisibleNonInert(leg, false) || !_isActiveMenu(sub)) return false;
    const legSt = leg.getAttribute('data-state');
    if (legSt && legSt !== 'open') return false;
    const legExp = leg.getAttribute('aria-expanded');
    if (legExp && legExp !== 'true') return false;
    const subSt = sub.getAttribute('data-state');
    if (!subSt && legExp !== 'true') return false;
    return true;
  };
"""

_LEGACY_MENU_ITEM = "(() => {\n" + _OWNED_LEGACY_SUBMENU_FN + """
  return _legMenuItem(_activePicker());
})()"""

_LEGACY_VISIBLE_ITEM = "(() => {\n" + f"""
  const el = {_LEGACY_MENU_ITEM};
  if (!el) return null;
  const r = el.getBoundingClientRect();
  return (r.width > 0 && r.height > 0) ? el : null;
}})()"""

_MODEL_CHECK_STATE = "(() => {\n" + _MODEL_RADIO_LABEL_JS + _OWNED_LEGACY_SUBMENU_FN + r"""
  const g = _activePicker();
  if (!g) return null;
  const topLists = [...g.querySelectorAll('[data-model-picker-list]')]
    .filter(l => _belongsToMenu(g, l) && _isVisibleNonInert(l));
  const topContainers = topLists.length ? topLists : [g];
  const _rectOk = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const allRadios = [];
  for (const tc of topContainers) {
    if (!_isVisibleNonInert(tc)) continue;
    for (const r of tc.querySelectorAll('[role=menuitemradio]')) {
      if (_belongsToMenu(g, r) && _isVisibleNonInert(r) && _rectOk(r) && !allRadios.includes(r)) {
        allRadios.push(r);
      }
    }
  }
  const legs = _legMenuItems(g);
  const leg = legs.length === 1 ? legs[0] : null;
  const subs = _ownedLegacySubs(g);
  const openSubs = [];
  for (const l of legs) {
    for (const s of _ownedLegacySubsFor(g, l)) {
      if (_isSubmenuOpen(l, s) && !openSubs.includes(s)) openSubs.push(s);
    }
  }
  let subRadioCount = 0;
  for (const sub of openSubs) {
    for (const r of sub.querySelectorAll('[role=menuitemradio]')) {
      if (_belongsToMenu(sub, r) && _isVisibleNonInert(r) && _rectOk(r) && !allRadios.includes(r)) {
        allRadios.push(r);
        subRadioCount++;
      }
    }
  }
  const checked = allRadios.filter(r => r.getAttribute('aria-checked') === 'true');
  const toggleBtns = [...g.querySelectorAll('[role=menuitem]')]
    .filter(e => _belongsToMenu(g, e) && _isVisibleNonInert(e) && /选择模型|Select model/i.test(e.getAttribute('aria-label') || ''));
  return {
    radios: allRadios.length,
    toggle_count: toggleBtns.length,
    legacy_present: legs.length > 0,
    legacy_count: legs.length,
    legacy_expanded: legs.some(l => l.getAttribute('aria-expanded') === 'true' || l.getAttribute('data-state') === 'open'),
    submenu_ready: openSubs.length > 0 && subRadioCount > 0,
    sub_ids: subs.map(s => s.id).filter(Boolean),
    leg_ids: legs.map(l => l.id).filter(Boolean),
    leg_id: leg ? (leg.id || null) : null,
    count: checked.length,
    labels: checked.map(_radioLabel),
  };
})()"""

_PICKER_MODEL_TOGGLE_EL = "(() => {\n" + _PICKER_HELPERS_JS + r"""
  const g = _activePicker();
  if (!g) return null;
  const ts = [...g.querySelectorAll('[role=menuitem]')]
    .filter(e => _belongsToMenu(g, e) && _isVisibleNonInert(e) && /选择模型|Select model/i.test(e.getAttribute('aria-label') || ''));
  return ts.length === 1 ? ts[0] : null;
})()"""

_LEFT, _RIGHT = ("ArrowLeft", 37), ("ArrowRight", 39)


def _focus_slider(page):
    ok = page.evaluate("(() => { const c = " + _SLIDER_CTRL + "; if (c) c.focus(); return !!c; })()")
    if not ok:
        raise CdpError("定位失败：档位滑块（能力）")


def _effort_state(page):
    st = page.evaluate(_EFFORT_STATE)
    if not st or not st.get("label") or st.get("now") is None:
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
    return bool(page.evaluate("(() => {\n" + _PICKER_HELPERS_JS + "\n  return _activePickers().length > 0;\n})()"))


def _open_picker(page, attempts=3):
    """点开档位菜单。这个按钮是 toggle，所以每次都要先确认状态再决定点不点。"""
    for _ in range(attempts):
        if _picker_open(page):
            return
        guard_host(page)
        page.click_js(_EFFORT_BTN, "composer 档位按钮")
        deadline = time.time() + 5
        while time.time() < deadline:
            if _picker_open(page):
                return
            time.sleep(0.25)
    raise CdpError("等待超时：档位菜单展开")


def _merge_tracked(dst, src):
    if not src:
        return
    if isinstance(src, dict):
        for k in ("ids", "leg_ids"):
            for x in src.get(k) or ():
                if x and x not in dst[k]:
                    dst[k].append(x)
    else:
        for x in src:
            if x and x not in dst["ids"]:
                dst["ids"].append(x)


def _tracked_picker_ids(page):
    res = page.evaluate("(() => {\n" + _OWNED_LEGACY_SUBMENU_FN + r"""
  const ids = new Set();
  const legIds = new Set();
  for (const g of _activePickers()) {
    if (g.id) ids.add(g.id);
    for (const trig of g.querySelectorAll('[role=menuitem][aria-haspopup="menu"]')) {
      if (_belongsToMenu(g, trig) && trig.id) legIds.add(trig.id);
      const ctrl = trig.getAttribute && trig.getAttribute('aria-controls');
      if (ctrl) {
        for (const t of ctrl.split(/\s+/).filter(Boolean)) ids.add(t);
      }
    }
    for (const sub of _ownedLegacySubs(g)) {
      if (sub.id) ids.add(sub.id);
    }
  }
  for (const legId of legIds) {
    for (const m of document.querySelectorAll('[role="menu"]')) {
      if (_hasToken(m.getAttribute('aria-labelledby'), legId) && m.id) ids.add(m.id);
    }
  }
  return {ids: [...ids], leg_ids: [...legIds]};
})()""")
    return res or {"ids": [], "leg_ids": []}


def _picker_menus_open(page, tracked_ids=()):
    tracked = {"ids": [], "leg_ids": []}
    _merge_tracked(tracked, tracked_ids)
    return page.call_fn(_PICKER_HELPERS_JS + """
        if (_activePickers().length > 0) return true;
        for (const id of ARG.ids || []) {
            if (_isActiveMenu(document.getElementById(id))) return true;
        }
        for (const legId of ARG.leg_ids || []) {
            for (const m of document.querySelectorAll('[role="menu"]')) {
                if (_hasToken(m.getAttribute('aria-labelledby'), legId) && _isActiveMenu(m)) return true;
            }
        }
        return false;
    """, tracked)


def _close_picker(page, verify=True, tracked_ids=()):
    guard_host(page)
    tracked = {"ids": [], "leg_ids": []}
    _merge_tracked(tracked, tracked_ids)
    _merge_tracked(tracked, _tracked_picker_ids(page))
    for _ in range(3):
        if not _picker_menus_open(page, tracked):
            return
        _merge_tracked(tracked, _tracked_picker_ids(page))
        _escape(page, 1)
    if _picker_menus_open(page, tracked) and page.evaluate("document.visibilityState") == "hidden" and _picker_open(page):
        guard_host(page)
        page.click_js(_EFFORT_BTN, "关闭档位菜单", timeout=3)
    if verify and _picker_menus_open(page, tracked):
        raise CdpError("定位失败：档位菜单关闭后仍未收起")


def _hover_menu_item(page, finder_js, box):
    guard_host(page)
    if page.evaluate("document.visibilityState") == "hidden":
        res = page.evaluate(f"""(() => {{
            if (!{json.dumps(sorted(CHATGPT_HOSTS))}.includes(location.host)) return '__wrong_host__';
            const el = ({finder_js});
            if (!el) return false;
            const r = el.getBoundingClientRect();
            const x = r.left + r.width / 2, y = r.top + r.height / 2;
            const base = {{bubbles: true, cancelable: true, composed: true,
                          clientX: x, clientY: y, pointerId: 1, pointerType: 'mouse', isPrimary: true}};
            el.focus();
            el.dispatchEvent(new PointerEvent('pointerover', base));
            el.dispatchEvent(new PointerEvent('pointerenter', {{...base, bubbles: false}}));
            el.dispatchEvent(new PointerEvent('pointermove', base));
            el.dispatchEvent(new MouseEvent('mouseover', base));
            el.dispatchEvent(new MouseEvent('mouseenter', {{...base, bubbles: false}}));
            el.dispatchEvent(new MouseEvent('mousemove', base));
            return true;
        }})()""")
        if res == "__wrong_host__":
            guard_host(page)
    else:
        guard_host(page)
        page.call("Input.dispatchMouseEvent", {
            "type": "mouseMoved", "x": box["x"], "y": box["y"], "button": "none", "clickCount": 0,
        })


def _submenu_ready(page):
    st = page.evaluate(_MODEL_CHECK_STATE)
    return bool(st and st.get("submenu_ready"))


def _checked_model_from_state(st):
    if not st:
        raise CdpError("定位失败：档位菜单已关闭或无法读取模型列表")
    if st.get("legacy_expanded") and not st.get("submenu_ready"):
        return None
    if st["count"] > 1:
        raise CdpError(f"定位失败：模型菜单同时选中多项 {st.get('labels')}")
    if st.get("toggle_count", 0) > 1:
        raise CdpError(f"定位失败：模型切换入口存在 {st['toggle_count']} 个候选")
    if st.get("legacy_count", 0) > 1:
        raise CdpError(f"定位失败：模型菜单存在 {st['legacy_count']} 个较早模型入口")
    if st["count"] == 1:
        return st["labels"][0]
    return None


def _track_model_ids(tracked_ids, st):
    if tracked_ids is not None and st:
        leg_ids = list(st.get("leg_ids") or [])
        if st.get("leg_id") and st["leg_id"] not in leg_ids:
            leg_ids.append(st["leg_id"])
        _merge_tracked(tracked_ids, {
            "ids": st.get("sub_ids") or [],
            "leg_ids": leg_ids,
        })


def _read_checked_model(page, tracked_ids=None):
    """回读当前唯一选中模型；区分 UI 缺失（ui_changed）与有效列表零选中。"""
    guard_host(page)
    st = page.evaluate(_MODEL_CHECK_STATE)
    if not st:
        raise CdpError("定位失败：无法读取模型选择器状态")
    if st.get("legacy_expanded") and not st.get("submenu_ready"):
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            st = page.evaluate(_MODEL_CHECK_STATE)
            if st and (not st.get("legacy_expanded") or st.get("submenu_ready")):
                break
            time.sleep(0.15)
        if st and st.get("legacy_expanded") and not st.get("submenu_ready"):
            raise CdpError("定位失败：较早模型子菜单未渲染完")
    _track_model_ids(tracked_ids, st)

    model = _checked_model_from_state(st)
    if model is not None:
        return model

    # 切到模型列表后等待较早模型可命中或顶层唯一选中项出现。
    if page.hit_point(_LEGACY_VISIBLE_ITEM) is None and page.evaluate(f"!!{_PICKER_MODEL_TOGGLE_EL}"):
        guard_host(page)
        page.click_js(_PICKER_MODEL_TOGGLE_EL, "切换模型列表", timeout=5)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            st = page.evaluate(_MODEL_CHECK_STATE)
            _track_model_ids(tracked_ids, st)
            if not st:
                raise CdpError("定位失败：切换模型列表后菜单消失")
            model = _checked_model_from_state(st)
            if model is not None and (not st.get("legacy_expanded") or st.get("submenu_ready")):
                return model
            if page.hit_point(_LEGACY_VISIBLE_ITEM) is not None and st["radios"] > 0:
                break
            time.sleep(0.15)
        st = page.evaluate(_MODEL_CHECK_STATE)
        _track_model_ids(tracked_ids, st)
        if not st:
            raise CdpError("定位失败：切换模型列表后菜单消失")
        model = _checked_model_from_state(st)
        if model is not None:
            return model

    if not st.get("radios"):
        raise CdpError("定位失败：模型列表未挂载任何选项（menuitemradio 缺失）")
    if not st.get("legacy_present"):
        return None

    guard_host(page)
    box = page.wait_hittable(_LEGACY_VISIBLE_ITEM, "较早模型", timeout=4)
    _hover_menu_item(page, _LEGACY_VISIBLE_ITEM, box)
    deadline = time.monotonic() + 1.2
    while time.monotonic() < deadline:
        if _submenu_ready(page):
            break
        time.sleep(0.15)
    if not _submenu_ready(page):
        guard_host(page)
        page.evaluate(f"(() => {{ const el = {_LEGACY_VISIBLE_ITEM}; if (el) el.focus(); }})()")
        page.press("ArrowRight", 39, times=1, gap=0.35)
        if not _submenu_ready(page):
            guard_host(page)
            page.click_js(_LEGACY_VISIBLE_ITEM, "较早模型", timeout=2)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if _submenu_ready(page):
                break
            time.sleep(0.15)
    if not _submenu_ready(page):
        raise CdpError("定位失败：较早模型子菜单未展开")

    st = page.evaluate(_MODEL_CHECK_STATE)
    _track_model_ids(tracked_ids, st)
    if not st or not st.get("submenu_ready"):
        raise CdpError("定位失败：较早模型子菜单内容不可读")
    return _checked_model_from_state(st)


def configure(page, effort):
    """展开档位选择器，读回模型名，必要时改推理强度。

    返回 {model, effort_actual, available, touched}。

    这里刻意不做「已是目标档位就跳过」的优化：模型和当前档位都只在菜单里可见，
    不展开就读不到；而模型是钉死的（本项目只调推理强度、不切模型），
    每次提交都必须实测一眼，不能靠假设。
    """
    wants = _labels(effort)
    want = wants[0]
    succeeded = False
    tracked_ids = {"ids": [], "leg_ids": []}
    # 复用的标签页上可能残留着上一轮打开的菜单。不先清场就点，等于把它关掉。
    _close_picker(page, verify=True)
    try:
        _open_picker(page)
        _merge_tracked(tracked_ids, _tracked_picker_ids(page))
        toggle = page.evaluate(_MODEL_TOGGLE)
        st = _effort_state(page)

        if st["label"] in wants:
            model = _read_checked_model(page, tracked_ids)
            res = {"model": model, "model_toggle": toggle,
                   "effort_actual": st["label"], "available": [], "touched": False}
            succeeded = True
            return res

        before = st["now"]
        hit, seen = _walk_efforts(page, wants)
        if hit is None:
            # 没这一档就把滑块推回原位再报错——不能让一次失败的提交顺手改掉
            # 账号级的推理强度偏好，那会影响下一个作业。
            cur = _effort_state(page)["now"]
            if cur != before:
                key, vk = (_RIGHT if before > cur else _LEFT)
                page.press(key, vk, times=abs(before - cur))
            raise EffortNotFound(want, seen)

        # 回读复验：滑块是异步更新的，不复验就可能把「还没生效」当成功。
        settled = _effort_state(page)["label"]
        if settled not in wants:
            raise CdpError(f"档位没设上：要 {want}，滑块停在 {settled}")
        # 档位改过之后 toggle 会跟着变（Pro 档显示「6.3 Astra Pro」），且切完档后需统一再核一次模型唯一性。
        toggle = page.evaluate(_MODEL_TOGGLE)
        model = _read_checked_model(page, tracked_ids)
        res = {"model": model, "model_toggle": toggle,
               "effort_actual": settled, "available": seen, "touched": True}
        succeeded = True
        return res
    finally:
        if succeeded:
            _close_picker(page, verify=True, tracked_ids=tracked_ids)
        else:
            try:
                _close_picker(page, verify=False, tracked_ids=tracked_ids)
            except WrongPage:
                raise
            except (CdpError, OSError):
                pass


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
    const _inComposer = e => !!(_composer && _composer.contains(e));
    const _chipRmBtns = () => [..._form.querySelectorAll('button,[role=button]')].filter(
        b => !_inComposer(b) && /^(移除粘贴的文本附件|Remove pasted text(?: attachment)?)$/i.test((b.getAttribute('aria-label') || '').trim()));
    const _hit = e => /在文本(?:字段|框)中显示|Show in text (?:field|box)/i.test(e.textContent);
    const _chipLeafHits = () => [..._form.querySelectorAll('*')]
        .filter(e => !_inComposer(e) && _hit(e) && ![...e.children].some(_hit));
    const _chipBoxes = () => {
        const rms = _chipRmBtns();
        const hits = _chipLeafHits();
        const _isBtnEl = e => !!(e && e.matches && e.matches('button,[role=button]'));
        const _hasChainId = n => !!(n && n.getAttribute && (n.getAttribute('data-id') || n.getAttribute('data-testid')));
        const _CHROME_ACT_RE = /^(?:menu|more(?:\\s+(?:actions?|options?))?|options?|actions?|close|dismiss|expand|collapse|clear(?:\\s+all)?|菜单|更多(?:操作|选项)?|选项|关闭|展开|收起|清空(?:全部)?)$/i;
        const _hasCardId = n => !!(n && n.getAttribute && n.getAttribute('data-id'));
        const _hasListHeading = n => !!(n && [...n.children].some(c =>
            /^H[1-6]$/.test((c.tagName || '').toUpperCase())
            || (c.getAttribute && c.getAttribute('role') === 'heading')));
        const _btnLabel = b => {
            const al = (b && b.getAttribute && (b.getAttribute('aria-label') || '')).trim();
            if (al) return al;
            let out = '';
            for (const c of ((b && b.childNodes) || [])) out += _nonChromeText(c);
            return out.trim();
        };
        const _nonChromeText = node => {
            if (!node) return '';
            if (node.nodeType === 3) return node.data || '';
            if ((node.tagName || '').toLowerCase() === 'svg') return '';
            if (_isBtnEl(node)) {
                const bl = _btnLabel(node);
                return _CHROME_ACT_RE.test(bl) ? '' : bl;
            }
            let out = '';
            for (const c of (node.childNodes || [])) out += _nonChromeText(c);
            return out;
        };
        const _isExplicitCardAttr = n => {
            if (!n || !n.getAttribute) return false;
            if (n.hasAttribute && n.hasAttribute('data-pasted-text')) return true;
            const tid = (n.getAttribute('data-testid') || '').trim();
            return /^(?:pasted[-_]text(?:[-_]attachment)?|text[-_]attachment|user[-_]message[-_]attachment|attachment[-_]card|pasted[-_]card)$/i.test(tid);
        };
        const _isListContainer = n => {
            if (!n || n === _form || _isExplicitCardAttr(n)) return false;
            const role = (n.getAttribute && (n.getAttribute('role') || '')).toLowerCase();
            if (role === 'list' || role === 'region' || role === 'group') return true;
            if (_hasListHeading(n)) return true;
            const did = (n.getAttribute && (n.getAttribute('data-id') || '')).trim();
            if (/^(?:attachments?|files?|uploads?|documents?|cards|list)$/i.test(did)
                || /(?:^|[-_])(?:attachments|files|uploads|documents|cards|list)(?:$|[-_])/i.test(did)) return true;
            const tid = (n.getAttribute && (n.getAttribute('data-testid') || '')).trim();
            const al = (n.getAttribute && (n.getAttribute('aria-label') || '')).trim();
            const ttl = (n.getAttribute && (n.getAttribute('title') || '')).trim();
            if (/(?:^|[-_])(?:attachments|files|uploads|documents|cards|list|container|wrapper|bar)(?:$|[-_])/i.test(tid)) return true;
            if (/^(?:attachments?|files?|uploads?|documents?)(?:\\b|\\s|$|[:：(（\\[0-9])|^(?:附件(?:列表)?|文件(?:列表)?)(?:\\s|$|[:：(（\\[0-9])/i.test(al)) return true;
            if (/^(?:attachments?|files?|uploads?|documents?)(?:\\b|\\s|$|[:：(（\\[0-9])|^(?:附件(?:列表)?|文件(?:列表)?)(?:\\s|$|[:：(（\\[0-9])/i.test(ttl)) return true;
            return false;
        };
        const _isGenericListText = s => {
            const t = (s || '').replace(/\\s+/g, ' ').trim();
            if (!t) return true;
            if (/^(?:attachments?|files?|uploads?|documents?|pasted\\s+texts?|附件|文件|粘贴文本)(?:\\s*(?:[:：]|\\(\\s*\\d+\\s*\\)|（\\s*\\d+\\s*）|\\[\\s*\\d+\\s*\\]|\\d+))*\\s*$/i.test(t)) return true;
            if (/^\\d+\\s*(?:attachments?|files?|uploads?|items?|个附件|个文件|项)$/i.test(t)) return true;
            return /^[.\\s⋮⋯•…_-]*$/.test(t);
        };
        const _hasParentCardAttr = n => !!(_hasCardId(n) && !_isListContainer(n)) || _isExplicitCardAttr(n);
        const _wrapsChain = (node, isTarget) => {
            let cur = node;
            for (let d = 0; d < 5 && cur && cur !== _form; d++) {
                if (isTarget(cur)) return true;
                if (_hasChainId(cur)) return false;
                if ([...cur.childNodes].some(n => n.nodeType === 3 && n.data.trim())) return false;
                if (cur.children.length === 1) {
                    cur = cur.children[0];
                    continue;
                }
                if (_isBtnEl(cur)) {
                    const hitKids = [...cur.children].filter(k => isTarget(k) || (k.querySelectorAll && [...k.querySelectorAll('*')].some(isTarget)));
                    const nonSvgKids = [...cur.children].filter(k => (k.tagName || '').toLowerCase() !== 'svg');
                    if (hitKids.length === 1 && nonSvgKids.length <= 1) {
                        cur = hitKids[0];
                        continue;
                    }
                }
                return false;
            }
            return !!cur && isTarget(cur);
        };
        const _isUploadRmBtn = b => /^(?:移除|Remove\\b)/i.test((b.getAttribute('aria-label') || '').trim());
        const _parentHasCardEvidence = (p, box, hitSet) => {
            if (_isListContainer(p)) return false;
            if (_hasParentCardAttr(p)) return true;
            if ([...p.childNodes].some(n => n.nodeType === 3 && n.data.trim() && !_isGenericListText(n.data))) return true;
            return [...p.children].some(s => {
                if (s === box || hitSet.has(s)) return false;
                if (rms.some(c => s === c || s.contains(c)) || hits.some(c => s === c || s.contains(c))) return false;
                if ((s.tagName || '').toLowerCase() === 'svg') return false;
                if (/^H[1-6]$/.test((s.tagName || '').toUpperCase())
                    || (s.getAttribute && s.getAttribute('role') === 'heading')) return false;
                const sBtns = _isBtnEl(s) ? [s] : [...s.querySelectorAll('button,[role=button]')];
                if (sBtns.some(_isUploadRmBtn)) return false;
                const nonChromeBtns = sBtns.filter(b => {
                    const bl = _btnLabel(b);
                    return bl && !_CHROME_ACT_RE.test(bl) && !_isGenericListText(bl);
                });
                const sTxt = _nonChromeText(s).trim();
                const hasRealTxt = !!sTxt && !_isGenericListText(sTxt);
                return _hasParentCardAttr(s) || nonChromeBtns.length > 0 || hasRealTxt;
            });
        };
        const findBox = a => {
            let box = a.parentElement;
            if (!box || box === _form || _isListContainer(box)
                || rms.filter(c => box === c || box.contains(c)).length > 1
                || hits.filter(c => box === c || box.contains(c)).length > 1) {
                return a;
            }
            const directHitSibs = new Set([...box.children].filter(ch => ch !== a && hits.some(h => ch === h || ch.contains(h))));
            const boxEvidence = _parentHasCardEvidence(box, a, directHitSibs);
            if ([...box.children].some(ch => {
                if (ch === a) return false;
                const btns = _isBtnEl(ch) ? [ch] : [...ch.querySelectorAll('button,[role=button]')];
                if (btns.some(_isUploadRmBtn)) return true;
                const chHits = hits.filter(h => ch === h || ch.contains(h));
                if (chHits.length > 0 && !_isExplicitCardAttr(box)) {
                    const wrappedHit = chHits.some(h => h !== ch) || btns.length > 1;
                    if (wrappedHit && !boxEvidence) return true;
                }
                return false;
            })) {
                return a;
            }
            while (box && box !== _form) {
                if (_isListContainer(box)
                    || rms.filter(c => box === c || box.contains(c)).length > 1
                    || hits.filter(c => box === c || box.contains(c)).length > 1) return a;
                const p = box.parentElement;
                if (!p || p === _form
                    || _isListContainer(p)
                    || rms.filter(c => p === c || p.contains(c)).length > 1
                    || hits.filter(c => p === c || p.contains(c)).length > 1) break;
                const hitSibs = new Set([...p.children].filter(ch => ch !== box && hits.some(h => ch === h || ch.contains(h))));
                const cardEvidence = _parentHasCardEvidence(p, box, hitSibs);
                const explicitSingleCardParent = _isExplicitCardAttr(p) && !_hasParentCardAttr(box);
                const siblingCardBranch = [...p.children].some(ch => {
                    if (ch === box) return false;
                    const chHits = hits.filter(h => ch === h || ch.contains(h));
                    const btns = _isBtnEl(ch) ? [ch] : [...ch.querySelectorAll('button,[role=button]')];
                    if (btns.some(_isUploadRmBtn)) return true;
                    if (explicitSingleCardParent && !_hasParentCardAttr(ch)) return false;
                    if (btns.length > 1) return true;
                    if (chHits.length > 0) {
                        return !(
                            chHits.length === 1
                            && _wrapsChain(box, n => n === a)
                            && _wrapsChain(ch, n => n === chHits[0])
                            && cardEvidence
                        );
                    }
                    if (btns.length === 1) {
                        if ((_hasParentCardAttr(p) && !_hasParentCardAttr(box) && !_hasParentCardAttr(ch))
                            || (_hasCardId(p) && !_hasCardId(box) && !_hasCardId(ch))
                            || (_hasChainId(p) && !_hasChainId(box) && !_hasChainId(ch))) return false;
                        if (!_wrapsChain(box, n => n === a)) return true;
                        return false;
                    }
                    return false;
                });
                if (siblingCardBranch) break;
                box = p;
            }
            return box && box !== _form ? box : null;
        };
        const rmEntries = rms.map(a => ({anchor: a, box: findBox(a)}));
        const rmBoxes = rmEntries.map(e => e.box).filter(Boolean);
        const findHitBox = h => {
            const b = findBox(h);
            if (!b || rmBoxes.some(rb => b !== rb && b.contains(rb))) return h;
            return b;
        };
        const legEntries = hits
            .filter(h => !rms.includes(h) && !rmBoxes.some(b => b.contains(h)))
            .map(h => ({anchor: h, box: findHitBox(h)}));
        return [...rmEntries, ...legEntries];
    };
    const chips = () => _chipBoxes().length;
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

_SYNC_SHA256_JS = r"""
    const _sha256Hex = s => {
        const bytes = new TextEncoder().encode(s);
        const K = [
            0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
            0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
            0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
            0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
            0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
            0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
            0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
            0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2
        ];
        const H = [0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19];
        const bitLen = bytes.length * 8;
        const nBlocks = Math.ceil((bytes.length + 9) / 64);
        const w = new Uint32Array(nBlocks * 16);
        for (let i = 0; i < bytes.length; i++) w[i >> 2] |= bytes[i] << (24 - (i & 3) * 8);
        w[bytes.length >> 2] |= 0x80 << (24 - (bytes.length & 3) * 8);
        w[w.length - 2] = Math.floor(bitLen / 0x100000000);
        w[w.length - 1] = bitLen >>> 0;
        const rotr = (x, n) => (x >>> n) | (x << (32 - n));
        const m = new Int32Array(64);
        for (let off = 0; off < w.length; off += 16) {
            for (let i = 0; i < 16; i++) m[i] = w[off + i];
            for (let i = 16; i < 64; i++) {
                const s0 = rotr(m[i-15], 7) ^ rotr(m[i-15], 18) ^ (m[i-15] >>> 3);
                const s1 = rotr(m[i-2], 17) ^ rotr(m[i-2], 19) ^ (m[i-2] >>> 10);
                m[i] = (m[i-16] + s0 + m[i-7] + s1) | 0;
            }
            let [a,b,c,d,e,f,g,h] = H;
            for (let i = 0; i < 64; i++) {
                const S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
                const ch = (e & f) ^ (~e & g);
                const t1 = (h + S1 + ch + K[i] + m[i]) | 0;
                const S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
                const maj = (a & b) ^ (a & c) ^ (b & c);
                const t2 = (S0 + maj) | 0;
                h = g; g = f; f = e; e = (d + t1) | 0;
                d = c; c = b; b = a; a = (t1 + t2) | 0;
            }
            H[0]=(H[0]+a)|0; H[1]=(H[1]+b)|0; H[2]=(H[2]+c)|0; H[3]=(H[3]+d)|0;
            H[4]=(H[4]+e)|0; H[5]=(H[5]+f)|0; H[6]=(H[6]+g)|0; H[7]=(H[7]+h)|0;
        }
        return H.map(v => (v >>> 0).toString(16).padStart(8, '0')).join('');
    };
    const _verifyTextShaSync = expectedSha => {
        if (!expectedSha) return true;
        return _sha256Hex(_logical().trim()) === expectedSha;
    };
"""

_CHIP_LABELS_FN = r"""
    const _CHIP_CHROME_LBL_RE = /^(?:menu|more(?:\s+(?:actions?|options?))?|options?|actions?|close|dismiss|expand|collapse|菜单|更多(?:操作|选项)?|选项|关闭|展开|收起)$/i;
    const _chipLabels = () => {
        const rms = _chipRmBtns();
        return _chipBoxes().map(({box}) => {
            if (!box || box === _form) return [];
            return [...box.querySelectorAll('button,[role=button]')]
                .filter(b => !rms.includes(b) && !_hit(b))
                .map(b => (b.getAttribute('aria-label') || '').trim())
                .filter(lbl => lbl && !_CHIP_CHROME_LBL_RE.test(lbl));
        });
    };
    const _chipLabelFlags = () => _chipLabels().map(c => c.length > 0);
    const _chipHashParts = (baseOnly=false) => {
        const rms = _chipRmBtns();
        const boxes = _chipBoxes();
        const labelsList = _chipLabels();
        return boxes.map(({anchor, box}, idx) => {
            const labels = baseOnly ? [] : (labelsList[idx] || []);
            const root = (box && box !== _form) ? box : anchor;
            if (!root || root === _form) return _sha256Hex(JSON.stringify({l: labels, t: '', s: [], a: []}));
            const _isPreviewBtn = el => !!(el && el.matches && el.matches('button,[role=button]') && !rms.includes(el) && !_hit(el));
            const _inPreviewBtn = el => {
                const btn = el && el.closest ? el.closest('button,[role=button]') : null;
                return !!(btn && _isPreviewBtn(btn));
            };
            let bt = '';
            if (!baseOnly) {
                bt = (root.innerText || root.textContent || '').replace(/\s+/g, ' ').trim();
            } else {
                const parts = [];
                const walkText = n => {
                    if (!n) return;
                    if (n.nodeType === 3) { parts.push(n.data); return; }
                    if (n.nodeType !== 1) return;
                    if (n !== root && _isPreviewBtn(n)) return;
                    [...n.childNodes].forEach(walkText);
                };
                walkText(root);
                bt = parts.join(' ').replace(/\s+/g, ' ').trim();
            }
            const sig = [...root.querySelectorAll('button,[role=button]')].filter(b => {
                if (!baseOnly) return true;
                return rms.includes(b) || _hit(b);
            }).map(b => [
                rms.includes(b) ? 'rm' : (_hit(b) ? 'hit' : 'btn'),
                (b.getAttribute('aria-label') || '').trim(),
                (b.textContent || '').replace(/\s+/g, ' ').trim(),
            ]);
            const attrEls = [root, ...root.querySelectorAll('[data-testid],[data-id],[title],[aria-label]')]
                .filter(el => !baseOnly || el === root || !_inPreviewBtn(el));
            const attrs = attrEls.map(el => [
                el.getAttribute('data-testid') || '',
                el.getAttribute('data-id') || '',
                el.getAttribute('title') || '',
                (baseOnly && _isPreviewBtn(el)) ? '' : (el.getAttribute('aria-label') || ''),
            ]).filter(row => row.some(Boolean));
            return _sha256Hex(JSON.stringify({l: labels, t: bt, s: sig, a: attrs}));
        });
    };
    const _chipHashes = () => _chipHashParts(false);
    const _chipBaseHashes = () => _chipHashParts(true);
"""

_DOM_REFS_JS = r"""
    const _domRefsStore = () => {
        if (!globalThis.__cghDomRefs) {
            Object.defineProperty(globalThis, '__cghDomRefs', {
                value: new Map(),
                configurable: true,
            });
        }
        return globalThis.__cghDomRefs;
    };
    const _saveDomRefs = (uploads, chipAnchors) => {
        const m = _domRefsStore();
        while (m.size >= 8) {
            const first = m.keys().next().value;
            m.delete(first);
        }
        const tok = 't_' + Math.random().toString(36).slice(2) + '_' + Date.now();
        m.set(tok, {uploads: new Set(uploads || []), chips: new Set(chipAnchors || [])});
        return tok;
    };
    const _hasTrackedChips = tok => {
        if (!tok) return false;
        const m = globalThis.__cghDomRefs;
        const rec = m && m.get(tok);
        return !!(rec && rec.chips && rec.chips.size > 0);
    };
    const _isEmptyChipRecord = tok => {
        if (!tok) return false;
        const m = globalThis.__cghDomRefs;
        const rec = m && m.get(tok);
        return !!(rec && rec.chips && rec.chips.size === 0);
    };
    const _checkDomRefs = (tok, kind, curEls) => {
        if (!tok) return true;
        const m = globalThis.__cghDomRefs;
        const rec = m && m.get(tok);
        const allow = rec && rec[kind];
        if (!allow) return false;
        return curEls.every(el => allow.has(el));
    };
"""

_CLEAR_COMPOSER_JS = r"""
    const _clearComposer = async (el, rootOnly=false, expectedSha=null, guardOpts=null) => {
        const _chipGuardWhy = () => {
            if (!guardOpts) return null;
            if (guardOpts.expected_chips !== undefined && guardOpts.expected_chips !== null && chips() !== guardOpts.expected_chips) {
                return 'chips_changed';
            }
            if (Array.isArray(guardOpts.expected_chip_hashes) && typeof _chipHashes === 'function') {
                const ch = _chipHashes();
                const exp = guardOpts.expected_chip_hashes;
                if (ch.length !== exp.length || ch.some((v, idx) => v !== exp[idx])) return 'chips_changed';
            }
            if (guardOpts.require_enabled_expand && chips() > 0 && typeof _sendEnabled === 'function') {
                const bxs = _chipBoxes();
                if (!bxs.length || bxs.length !== chips()) return 'expand_disabled';
                for (const bx of bxs) {
                    const b = (bx.anchor && bx.anchor.closest && bx.anchor.closest('button,[role=button]')) || bx.anchor;
                    if (!b || !_sendEnabled(b) || !_hit(bx.anchor)) return 'expand_disabled';
                }
            }
            return null;
        };
        const clrStartPath = location.pathname;
        if (_hostBad()) return 'wrong_host';
        if (location.pathname !== clrStartPath) return 'path_changed';
        if (rootOnly && !_safeRoot()) return 'not_safe_root';
        if (!_verifyTextShaSync(expectedSha)) return 'text_sha_mismatch';
        const cg0 = _chipGuardWhy();
        if (cg0) return cg0;
        if (!_logical().trim()) return 'ok';
        el.focus();
        if (_hostBad()) return 'wrong_host';
        if (location.pathname !== clrStartPath) return 'path_changed';
        if (rootOnly && !_safeRoot()) return 'not_safe_root';
        if (document.activeElement !== el) return 'failed';
        const selection = window.getSelection(), range = document.createRange();
        range.selectNodeContents(el);
        selection.removeAllRanges();
        selection.addRange(range);
        if (_hostBad()) return 'wrong_host';
        if (location.pathname !== clrStartPath) return 'path_changed';
        if (rootOnly && !_safeRoot()) return 'not_safe_root';
        if (!_verifyTextShaSync(expectedSha)) return 'text_sha_mismatch';
        const cg1 = _chipGuardWhy();
        if (cg1) return cg1;
        document.execCommand('delete');
        await new Promise(r => setTimeout(r, 150));
        if (_hostBad()) return 'wrong_host';
        if (location.pathname !== clrStartPath) return 'path_changed';
        if (rootOnly && !_safeRoot()) return 'not_safe_root';
        return (el.isConnected && document.activeElement === el && !_logical().trim()) ? 'ok' : 'failed';
    };
"""

_SAFE_ROOT_JS = """
    const _hostBad = () => (typeof ARG !== 'undefined' && ARG && Array.isArray(ARG.hosts) && ARG.hosts.length && !ARG.hosts.includes(location.host));
    const _safeRoot = () => {
        if (_hostBad()) return false;
        const c = """ + _COMPOSER + """;
        const r = c && c.getBoundingClientRect();
        return location.pathname === '/' && !!r && r.width > 0 && r.height > 0
            && _messageCount() === 0 && !(""" + _STOP_BTN + """);
    };
"""

_PASTE_JS = """
    const el = """ + _COMPOSER + """;
    if (!el) return {ok: false, why: 'no_composer'};
""" + _TEXT_JS + _SYNC_SHA256_JS + _CHIPS_JS + _MESSAGES_JS + _SAFE_ROOT_JS + _CLEAR_COMPOSER_JS + _SEND_ENABLED_FN + """
    const before = _messageCount();
    const chips_before = chips();
    const _normPath = p => ((p || '/').replace(/\\/+$/, '') || '/');
    const startPath = (ARG && ARG.expected_url_path) ? _normPath(ARG.expected_url_path) : _normPath(location.pathname);
    if (_hostBad())
        return {ok: false, why: 'wrong_host'};
    if (ARG.root_only && !_safeRoot())
        return {ok: false, why: 'not_safe_root'};
    if (_normPath(location.pathname) !== startPath)
        return {ok: false, why: 'path_changed'};
    if (ARG.require_empty_before && (_logical().trim().length > 0 || chips_before > 0))
        return {ok: false, why: 'draft_not_empty'};
    el.focus();
    if (_hostBad())
        return {ok: false, why: 'wrong_host'};
    if (_normPath(location.pathname) !== startPath)
        return {ok: false, why: 'path_changed'};
    if (ARG.clear) {
        const cr = _clearComposer(el, !!ARG.root_only, ARG.expected_sha256 || null, ARG.clear_guard || null);
        const resolved = await cr;
        if (resolved === 'wrong_host')
            return {ok: false, why: 'wrong_host'};
        if (resolved === 'path_changed')
            return {ok: false, why: 'path_changed'};
        if (resolved === 'not_safe_root')
            return {ok: false, why: 'not_safe_root'};
        if (resolved === 'text_sha_mismatch')
            return {ok: false, why: 'text_sha_mismatch'};
        if (resolved === 'chips_changed')
            return {ok: false, why: 'chips_changed'};
        if (resolved === 'expand_disabled')
            return {ok: false, why: 'expand_disabled'};
        if (resolved !== 'ok')
            return {ok: false, why: 'composer_clear_failed'};
    }
    if (_hostBad())
        return {ok: false, why: 'wrong_host'};
    if (ARG.root_only && !_safeRoot())
        return {ok: false, why: 'not_safe_root'};
    if (_normPath(location.pathname) !== startPath)
        return {ok: false, why: 'path_changed'};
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
            if (_hostBad()) return {ok: false, why: 'wrong_host'};
            if (_normPath(location.pathname) !== startPath) return {ok: false, why: 'path_changed'};
            if (ARG.root_only && !_safeRoot()) return {ok: false, why: 'not_safe_root'};
            if (_logical().trim().length > 0 || chips() > chips_before) break;
        }
        if (_logical().trim().length === 0 && chips() === chips_before) {
            if (_hostBad()) return {ok: false, why: 'wrong_host'};
            if (ARG.root_only && !_safeRoot()) return {ok: false, why: 'not_safe_root'};
            if (_normPath(location.pathname) !== startPath) return {ok: false, why: 'path_changed'};
            el.focus();
            if (_hostBad()) return {ok: false, why: 'wrong_host'};
            if (ARG.root_only && !_safeRoot()) return {ok: false, why: 'not_safe_root'};
            if (_normPath(location.pathname) !== startPath) return {ok: false, why: 'path_changed'};
            const _badCtx = () => _hostBad() || (ARG.root_only && !_safeRoot()) || _normPath(location.pathname) !== startPath;
            const lines = ARG.text.split('\\n');
            for (let i = 0; i < lines.length; i++) {
                if (_badCtx()) break;
                if (i) {
                    document.execCommand('insertParagraph');
                    if (_badCtx()) break;
                }
                if (lines[i]) document.execCommand('insertText', false, lines[i]);
            }
            if (_hostBad()) return {ok: false, why: 'wrong_host'};
            if (ARG.root_only && !_safeRoot()) return {ok: false, why: 'not_safe_root'};
            if (_normPath(location.pathname) !== startPath) return {ok: false, why: 'path_changed'};
        }
    }

    // 不是 sleep 后拍一张照：超长正文转附件要走「清空 composer → 建附件 → chip 出现 →
    // 可发送」好几步，固定等待会采样到中间态。这里轮询到形态稳定为止。
    const want = ARG.text.trim().length;
    const deadline = Date.now() + ARG.budget;
    let last = null, stable = 0, settledHit = (want === 0);
    while (Date.now() < deadline) {
        await new Promise(r => setTimeout(r, 250));
        if (_hostBad()) return {ok: false, why: 'wrong_host'};
        if (_normPath(location.pathname) !== startPath) return {ok: false, why: 'path_changed'};
        const now = {len: _logical().trim().length, chips: chips()};
        const settled = (now.len >= want * 0.99) || (now.len === 0 && now.chips > chips_before);
        // 约 8k~10k 字接近 ChatGPT 自动转文本卡片阈值，可能延迟折叠；未成卡片时多等稳定。
        const needStable = (want >= 7000 && now.chips === chips_before) ? 6 : 2;
        if (last && now.len === last.len && now.chips === last.chips) {
            if (++stable >= needStable && settled) { settledHit = true; break; }
        } else { stable = 0; }
        last = now;
    }
    if (_hostBad()) return {ok: false, why: 'wrong_host'};
    if (_normPath(location.pathname) !== startPath) return {ok: false, why: 'path_changed'};
    const sendBtn = """ + _SEND_BTN + """;
    return {ok: true, len: _logical().trim().length,
            inner_len: el.innerText.trim().length,
            chips_before: chips_before, chips_after: chips(),
            settled: settledHit,
            send_enabled: sendBtn ? _sendEnabled(sendBtn) : null,
            msgs_delta: _messageCount() - before};
"""

# 清残留附件：selectAll+delete 只清 composer，**清不掉附件**（2026-08-21 实测）。
# 2026-11-26 新版卡片自带「移除粘贴的文本附件」移除键，优先直点删除；
# 旧版卡片没有移除键时，继续回退点「在文本框/字段中显示」还原成内联文本再删。
_DROP_CHIPS_JS = """
""" + _TEXT_JS + _SYNC_SHA256_JS + _CHIPS_JS + _CHIP_LABELS_FN + _DOM_REFS_JS + _MESSAGES_JS + _SAFE_ROOT_JS + _SEND_ENABLED_FN + _CLEAR_COMPOSER_JS + r"""
    const el = """ + _COMPOSER + r""";
    if (!el) return {chips: chips(), composer: -1, why: 'no_composer'};
    const _normPath = p => ((p || '/').replace(/\/+$/, '') || '/');
    const dropStartPath = (ARG && ARG.expected_url_path) ? _normPath(ARG.expected_url_path) : _normPath(location.pathname);
    if (_normPath(location.pathname) !== dropStartPath)
        return {chips: chips(), composer: -1, why: 'path_changed'};
    const rootOnly = !!(ARG && ARG.root_only);
    const clearText = !ARG || ARG.clear_text !== false;
    let activeSha = (ARG && ARG.expected_sha256) || null;
    const preCollapseSha = activeSha;
    const emptySha = (ARG && ARG.empty_sha256) || null;
    let collapsedTriggered = false;
    const expectedChips = (ARG && ARG.expected_chips !== undefined && ARG.expected_chips !== null) ? ARG.expected_chips : null;
    const expectedJobId = (ARG && ARG.expected_job_id) || null;
    const expectedChipIds = (ARG && Array.isArray(ARG.expected_chip_ids)) ? ARG.expected_chip_ids : null;
    const expectedChipHashes = (ARG && Array.isArray(ARG.expected_chip_hashes)) ? ARG.expected_chip_hashes : null;
    const expectedCollapsedHashes = (ARG && Array.isArray(ARG.expected_collapsed_hashes)) ? ARG.expected_collapsed_hashes : null;
    const expectedChipBaseHashes = (ARG && Array.isArray(ARG.expected_chip_base_hashes)) ? ARG.expected_chip_base_hashes : null;
    const expectedChipLabelFlags = (ARG && Array.isArray(ARG.expected_chip_label_flags)) ? ARG.expected_chip_label_flags : null;
    const expectedDomToken = (ARG && ARG.expected_dom_token) || null;
    const fallbackDomToken = (ARG && ARG.fallback_dom_token) || null;
    const expectedCollapsedTextSha256 = (ARG && ARG.expected_collapsed_text_sha256) || null;
    const allowAnyHandoff = !!(ARG && ARG.allow_any_handoff);
    const _countsOf = arr => {
        const m = new Map();
        for (const x of arr) m.set(x, (m.get(x) || 0) + 1);
        return m;
    };
    const _subsetMultiset = (sub, sup) => {
        const ms = _countsOf(sub), mp = _countsOf(sup);
        for (const [k, v] of ms.entries()) {
            if ((mp.get(k) || 0) < v) return false;
        }
        return true;
    };
    const _extractHandoffId = cands => {
        if (!cands || cands.length !== 1) return null;
        const lbl = cands[0];
        const mh = lbl.match(/^\s*#\s*Handoff\s+(hf_\d{8}_[0-9a-z]{6})\b/);
        if (!mh) return null;
        return (/^\s*#\s*Handoff\s+hf_\d{8}_[0-9a-z]{6}\s*·\s*\d{4}-\d{2}-\d{2}\b/.test(lbl)
            || lbl.includes('CGH_RESULT_' + mh[1])) ? mh[1] : null;
    };
    const _isJobLabel = (cands, jobId = expectedJobId) => {
        if (!jobId) return false;
        return _extractHandoffId(cands) === jobId;
    };
    let prevHashes = null;
    let allowedAnchors = null;
    const _guardChipStep = (step) => {
        if (_hostBad()) return 'wrong_host';
        if (_normPath(location.pathname) !== dropStartPath) return 'path_changed';
        if (rootOnly && !_safeRoot()) return 'not_safe_root';
        const boxes = _chipBoxes();
        const curCount = boxes.length;
        const curLabels = _chipLabels();
        const curHashes = _chipHashes();
        const curBaseHashes = _chipBaseHashes();
        const collapsedOk = (step === 0) && !!expectedJobId && expectedChips === 0
            && !!activeSha && activeSha !== emptySha
            && curCount === 1 && !_logical().trim() && _isJobLabel(curLabels[0]);
        if (collapsedOk) {
            collapsedTriggered = true;
            activeSha = emptySha;
        }
        if (activeSha && !_verifyTextShaSync(activeSha)) return 'text_sha_mismatch';
        if (curCount === 0 && curHashes.length === 0) return 'ok';
        if (step === 0) {
            if (curLabels.length !== curCount) return 'chips_changed';
            if (expectedDomToken) {
                if (!collapsedOk || !_isEmptyChipRecord(expectedDomToken)) {
                    if (!_checkDomRefs(expectedDomToken, 'chips', boxes.map(x => x.anchor))) {
                        return 'chips_changed';
                    }
                } else if (fallbackDomToken && _hasTrackedChips(fallbackDomToken)
                           && !_checkDomRefs(fallbackDomToken, 'chips', boxes.map(x => x.anchor))) {
                    return 'chips_changed';
                }
            }
            if (expectedChips !== null) {
                const exactCount = curCount === expectedChips;
                if (!exactCount && !collapsedOk) return 'chips_changed';
                const upId = _extractHandoffId(curLabels[0]);
                const upgradedNoneToJob = exactCount && expectedChips === 1 && curCount === 1
                    && expectedChipIds && expectedChipIds.length === 1 && expectedChipIds[0] === null
                    && !(expectedChipLabelFlags && expectedChipLabelFlags[0] === true)
                    && (expectedJobId ? _isJobLabel(curLabels[0], expectedJobId) : (allowAnyHandoff && !!upId))
                    && (!expectedChipBaseHashes || (_subsetMultiset(curBaseHashes, expectedChipBaseHashes) && _subsetMultiset(expectedChipBaseHashes, curBaseHashes)));
                if (exactCount && !upgradedNoneToJob && expectedChipHashes !== null
                    && (!_subsetMultiset(curHashes, expectedChipHashes)
                        || !_subsetMultiset(expectedChipHashes, curHashes))) {
                    return 'chips_changed';
                }
                if (collapsedOk && expectedCollapsedHashes !== null
                    && (!_subsetMultiset(curHashes, expectedCollapsedHashes)
                        || !_subsetMultiset(expectedCollapsedHashes, curHashes))) {
                    return 'chips_changed';
                }
                if (!collapsedOk && expectedChipIds !== null && expectedChipIds.length) {
                    for (let idx = 0; idx < curLabels.length; idx++) {
                        const eid = expectedChipIds[idx];
                        if (eid && !_isJobLabel(curLabels[idx], eid)) return 'chips_changed';
                    }
                }
            } else if (expectedJobId) {
                if (curLabels.some(c => !_isJobLabel(c, expectedJobId))) return 'chips_changed';
            }
            prevHashes = curHashes;
            allowedAnchors = new Set(boxes.map(x => x.anchor));
            return 'ok';
        }
        if (allowedAnchors && boxes.some(x => !allowedAnchors.has(x.anchor))) {
            return 'chips_changed';
        }
        if (prevHashes !== null) {
            if (curHashes.length !== curCount || curHashes.length > prevHashes.length || !_subsetMultiset(curHashes, prevHashes)) {
                return 'chips_changed';
            }
            prevHashes = curHashes;
        }
        return 'ok';
    };
    let step = 0;
    for (let i = 0; i < 12 && _chipRmBtns().length > 0; i++) {
        const why = _guardChipStep(step++);
        if (why !== 'ok') return {chips: chips(), composer: _logical().trim().length, why};
        _chipRmBtns()[0].click();
        await new Promise(r => setTimeout(r, 400));
        if (_hostBad()) return {chips: chips(), composer: -1, why: 'wrong_host'};
        if (_normPath(location.pathname) !== dropStartPath) return {chips: chips(), composer: -1, why: 'path_changed'};
    }
    if (chips() > 0 && !clearText) {
        const why = _guardChipStep(step++);
        if (why !== 'ok') return {chips: chips(), composer: _logical().trim().length, why};
        const canVerifyCollapsed = (
            (collapsedTriggered && preCollapseSha && preCollapseSha !== emptySha)
            || (chips() === 1 && !!expectedCollapsedTextSha256)
        );
        if (!canVerifyCollapsed) {
            return {chips: chips(), composer: _logical().trim().length, why: 'text_sha_mismatch'};
        }
        const remBoxes = _chipBoxes();
        if (!remBoxes.length || remBoxes.some(bx => {
            const b = (bx.anchor && bx.anchor.closest && bx.anchor.closest('button,[role=button]')) || bx.anchor;
            return !b || !_sendEnabled(b) || !_hit(bx.anchor);
        })) {
            return {chips: chips(), composer: _logical().trim().length, why: 'expand_disabled'};
        }
        return {chips: chips(), composer: _logical().trim().length, why: 'clear_text_disabled'};
    }
    if (chips() > 0 && _logical().trim().length > 0) {
        const why = _guardChipStep(step++);
        if (why !== 'ok') return {chips: chips(), composer: _logical().trim().length, why};
        const cr0 = await _clearComposer(el, rootOnly, activeSha);
        if (cr0 === 'wrong_host') return {chips: chips(), composer: -1, why: 'wrong_host'};
        if (cr0 === 'path_changed') return {chips: chips(), composer: -1, why: 'path_changed'};
        if (cr0 === 'not_safe_root') return {chips: chips(), composer: -1, why: 'not_safe_root'};
        if (cr0 === 'text_sha_mismatch') return {chips: chips(), composer: _logical().trim().length, why: 'text_sha_mismatch'};
        if (cr0 !== 'ok') return {chips: chips(), composer: _logical().trim().length, why: 'composer_clear_failed'};
        if (emptySha) activeSha = emptySha;
    }
    for (let i = 0; i < 6 && chips() > 0; i++) {
        const why = _guardChipStep(step++);
        if (why !== 'ok') return {chips: chips(), composer: _logical().trim().length, why};
        const beforeExpandCount = chips();
        const beforeExpandLabels = _chipLabels();
        const trustedExpandedSha = (collapsedTriggered && preCollapseSha && preCollapseSha !== emptySha)
            ? preCollapseSha
            : ((i === 0 && beforeExpandCount === 1) ? expectedCollapsedTextSha256 : null);
        if (!trustedExpandedSha)
            return {chips: beforeExpandCount, composer: _logical().trim().length, why: 'text_sha_mismatch'};
        const box0 = _chipBoxes()[0];
        const btn = box0 && box0.anchor;
        if (!btn) break;
        if (allowedAnchors && !allowedAnchors.has(btn))
            return {chips: chips(), composer: _logical().trim().length, why: 'chips_changed'};
        const card0 = beforeExpandLabels[0] && beforeExpandLabels[0][0];
        if (rootOnly && !expectedJobId && !allowAnyHandoff && !card0)
            return {chips: chips(), composer: _logical().trim().length, why: 'text_sha_mismatch'};
        const checkId = expectedJobId || (allowAnyHandoff ? _extractHandoffId(beforeExpandLabels[0]) : null);
        const _isExpandedComplete = s => {
            if (!s) return false;
            if (_sha256Hex(s) !== trustedExpandedSha) return false;
            if (checkId) {
                const mh = s.match(/^\s*#\s*Handoff\s+(hf_\d{8}_[0-9a-z]{6})\b/);
                if (!mh || mh[1] !== checkId) return false;
                return s.includes('CGH_RESULT_' + checkId)
                    && new RegExp('CGH_END_' + checkId + '(?:\\s*\\n?```+)?\\s*$').test(s);
            }
            if (card0) {
                const pfx = card0.replace(/(?:\.\.\.|…)+$/g, '').trim().slice(0, 32);
                return !!pfx && s.startsWith(pfx);
            }
            return true;
        };
        let obsTampered = false;
        let obsSettled = null;
        const _handleExpRecords = recs => {
            if (!recs || !recs.length || obsTampered) return;
            const cur = _logical().trim();
            if (chips() < beforeExpandCount && cur.length > 0 && _isExpandedComplete(cur)) {
                if (obsSettled === null) {
                    obsSettled = cur;
                } else if (cur !== obsSettled) {
                    obsTampered = true;
                }
            } else if (obsSettled !== null && cur !== obsSettled) {
                obsTampered = true;
            }
        };
        const expObs = new MutationObserver(recs => _handleExpRecords(recs));
        expObs.observe(el, {childList: true, subtree: true, characterData: true});
        let snap0 = null;
        try {
            btn.click();
            _handleExpRecords(expObs.takeRecords());
            if (obsTampered)
                return {chips: chips(), composer: _logical().trim().length, why: 'text_sha_mismatch'};
            const _initCur = (chips() < beforeExpandCount && _logical().trim().length > 0) ? _logical().trim() : null;
            if (_initCur && _isExpandedComplete(_initCur)) {
                snap0 = _initCur;
                if (obsSettled === null) obsSettled = snap0;
            }
            const expDeadline = Date.now() + 1500;
            while (Date.now() < expDeadline) {
                await new Promise(r => setTimeout(r, 50));
                _handleExpRecords(expObs.takeRecords());
                if (_hostBad()) return {chips: chips(), composer: -1, why: 'wrong_host'};
                if (_normPath(location.pathname) !== dropStartPath) return {chips: chips(), composer: -1, why: 'path_changed'};
                if (rootOnly && !_safeRoot()) return {chips: chips(), composer: -1, why: 'not_safe_root'};
                if (obsTampered)
                    return {chips: chips(), composer: _logical().trim().length, why: 'text_sha_mismatch'};
                const curChipsNow = chips();
                const curExpNow = _logical().trim();
                if (curChipsNow < beforeExpandCount && curExpNow.length > 0 && _isExpandedComplete(curExpNow)) {
                    if (snap0 === null) {
                        snap0 = curExpNow;
                        if (obsSettled === null) obsSettled = snap0;
                    } else if (curExpNow !== snap0) {
                        return {chips: curChipsNow, composer: curExpNow.length, why: 'text_sha_mismatch'};
                    }
                } else if (snap0 !== null && curExpNow !== snap0) {
                    return {chips: curChipsNow, composer: curExpNow.length, why: 'text_sha_mismatch'};
                }
            }
            _handleExpRecords(expObs.takeRecords());
            if (obsTampered)
                return {chips: chips(), composer: _logical().trim().length, why: 'text_sha_mismatch'};
        } finally {
            expObs.disconnect();
        }
        if (_hostBad()) return {chips: chips(), composer: -1, why: 'wrong_host'};
        if (_normPath(location.pathname) !== dropStartPath) return {chips: chips(), composer: -1, why: 'path_changed'};
        if (rootOnly && !_safeRoot()) return {chips: chips(), composer: -1, why: 'not_safe_root'};
        if (chips() >= beforeExpandCount) return {chips: chips(), composer: _logical().trim().length, why: 'chips_changed'};
        const expanded = _logical().trim();
        if (!expanded || (snap0 !== null && expanded !== snap0) || (obsSettled !== null && expanded !== obsSettled))
            return {chips: chips(), composer: expanded.length, why: 'text_sha_mismatch'};
        if (_sha256Hex(expanded) !== trustedExpandedSha)
            return {chips: chips(), composer: expanded.length, why: 'text_sha_mismatch'};
        if (checkId) {
            const mh = expanded.match(/^\s*#\s*Handoff\s+(hf_\d{8}_[0-9a-z]{6})\b/);
            if (!mh || mh[1] !== checkId)
                return {chips: chips(), composer: expanded.length, why: 'text_sha_mismatch'};
            if (!expanded.includes('CGH_RESULT_' + checkId)
                || !new RegExp('CGH_END_' + checkId + '(?:\\s*\\n?```+)?\\s*$').test(expanded)) {
                return {chips: chips(), composer: expanded.length, why: 'text_sha_mismatch'};
            }
        } else if (card0) {
            const pfx = card0.replace(/(?:\.\.\.|…)+$/g, '').trim().slice(0, 32);
            if (!pfx || !expanded.startsWith(pfx))
                return {chips: chips(), composer: expanded.length, why: 'text_sha_mismatch'};
        }
        const cr1 = await _clearComposer(el, rootOnly, trustedExpandedSha);
        if (cr1 === 'wrong_host')
            return {chips: chips(), composer: -1, why: 'wrong_host'};
        if (cr1 === 'path_changed')
            return {chips: chips(), composer: -1, why: 'path_changed'};
        if (cr1 === 'not_safe_root')
            return {chips: chips(), composer: -1, why: 'not_safe_root'};
        if (cr1 === 'text_sha_mismatch')
            return {chips: chips(), composer: _logical().trim().length, why: 'text_sha_mismatch'};
        if (cr1 !== 'ok')
            return {chips: chips(), composer: _logical().trim().length, why: 'composer_clear_failed'};
        if (emptySha) activeSha = emptySha;
    }
    if (clearText) {
        const cr2 = await _clearComposer(el, rootOnly, activeSha);
        if (cr2 === 'wrong_host')
            return {chips: chips(), composer: -1, why: 'wrong_host'};
        if (cr2 === 'path_changed')
            return {chips: chips(), composer: -1, why: 'path_changed'};
        if (cr2 === 'not_safe_root')
            return {chips: chips(), composer: -1, why: 'not_safe_root'};
        if (cr2 === 'text_sha_mismatch')
            return {chips: chips(), composer: _logical().trim().length, why: 'text_sha_mismatch'};
        if (cr2 !== 'ok')
            return {chips: chips(), composer: _logical().trim().length, why: 'composer_clear_failed'};
    }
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


def verify_draft_uploads(draft, paths):
    """基于已采集的原子草稿快照核对上传件，避免读-验分离。"""
    got = draft.get("uploads") or []
    missing, extra = _match_upload_names(paths, got)
    if missing or extra:
        raise UploadMismatch(f"上传件对不上：缺 {missing}，多余 {extra}（页面上是 {got}）")
    return got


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


def _norm_url_path(path):
    return (path or "/").rstrip("/") or "/"


def _require_url_path(page, expected_url_path, what="操作", exc_cls=CdpError):
    if expected_url_path is None:
        return None
    return require_host_and_path(page, expected_url_path, what, exc_cls=exc_cls)


def require_host_and_path(page, expected_url_path, what="操作", exc_cls=CdpError):
    """在单次 page.url() 快照中原子核验白名单宿主与预期路径，不试探。"""
    raw_u = page.url()
    parsed = urlsplit(raw_u)
    host = parsed.netloc
    if parsed.scheme != "https" or host not in CHATGPT_HOSTS:
        raise WrongPage(f"{what}期间页面离开白名单域名：{host or _redact_secrets(raw_u)}")
    if expected_url_path is not None:
        cur_path = _norm_url_path(parsed.path)
        want_path = _norm_url_path(expected_url_path)
        if cur_path != want_path:
            raise exc_cls(f"{what}期间页面路径为 {cur_path}，与预期 {want_path} 不一致，保留现场，未继续")
    return host


def drop_uploads(page, timeout=30, root_only=False, allowed_names=None, expected_dom_token=None,
                 expected_url_path=None):
    """清掉输入框里遗留的上传件。返回清完之后还剩几个。

    和遗留附件卡片同样的道理：留着不清就会把上一个作业的文件一起发出去，
    而且还返回成功。这里只点每张卡片自己的移除键，不碰别的控件。
    root_only=True 时每次点击前同步复核仍处于安全根首页，页面变成对话或生成中立即中止。
    """
    guard_host(page)
    _require_url_path(page, expected_url_path, "清理上传件")
    res = page.call_fn(_UPLOADS_JS + _MESSAGES_JS + _SAFE_ROOT_JS + _DOM_REFS_JS + """
        const rootOnly = !!(ARG && ARG.root_only);
        const allowed = (ARG && Array.isArray(ARG.allowed_names)) ? ARG.allowed_names : null;
        const expectedDomToken = (ARG && ARG.expected_dom_token) || null;
        const _normPath = p => ((p || '/').replace(/\\/+$/, '') || '/');
        const counts = arr => {
            const m = new Map();
            for (const x of arr) m.set(x, (m.get(x) || 0) + 1);
            return m;
        };
        const sameMultiset = (a, b) => {
            if (a.length !== b.length) return false;
            const ma = counts(a), mb = counts(b);
            for (const [k, v] of ma.entries()) if (mb.get(k) !== v) return false;
            return true;
        };
        const isSubMultiset = (sub, sup) => {
            if (sub.length > sup.length) return false;
            const ms = counts(sub), mp = counts(sup);
            for (const [k, v] of ms.entries()) if ((mp.get(k) || 0) < v) return false;
            return true;
        };
        const startPath = (ARG && ARG.expected_url_path) ? _normPath(ARG.expected_url_path) : _normPath(location.pathname);
        if (_normPath(location.pathname) !== startPath) return {aborted_why: 'path_changed', left: _upBtns().length};
        let prevNames = null;
        let allowedBtns = null;
        for (let i = 0; i < 12 && _upBtns().length; i++) {
            if (_hostBad()) return {aborted_why: 'wrong_host', left: _upBtns().length};
            if (_normPath(location.pathname) !== startPath) return {aborted_why: 'path_changed', left: _upBtns().length};
            if (rootOnly && !_safeRoot()) return {aborted: true, left: _upBtns().length};
            const curBtns = _upBtns();
            const curNames = _upNames();
            if (i === 0) {
                if (expectedDomToken && !_checkDomRefs(expectedDomToken, 'uploads', curBtns)) {
                    return {aborted_why: 'uploads_changed', left: curNames.length};
                }
                if (allowed !== null && !sameMultiset(curNames, allowed)) {
                    return {aborted_why: 'uploads_changed', left: curNames.length};
                }
                allowedBtns = new Set(curBtns);
            } else {
                if (allowedBtns && curBtns.some(b => !allowedBtns.has(b))) {
                    return {aborted_why: 'uploads_changed', left: curNames.length};
                }
                if (prevNames !== null && !isSubMultiset(curNames, prevNames)) {
                    return {aborted_why: 'uploads_changed', left: curNames.length};
                }
            }
            prevNames = curNames;
            curBtns[0].click();
            await new Promise(r => setTimeout(r, 400));
            if (_hostBad()) return {aborted_why: 'wrong_host', left: _upBtns().length};
            if (_normPath(location.pathname) !== startPath) return {aborted_why: 'path_changed', left: _upBtns().length};
        }
        return {aborted: false, left: _upBtns().length};
    """, {"root_only": bool(root_only),
          "hosts": sorted(CHATGPT_HOSTS),
          "allowed_names": ([Path(p).name for p in allowed_names] if allowed_names is not None else None),
          "expected_dom_token": expected_dom_token,
          "expected_url_path": (_norm_url_path(expected_url_path) if expected_url_path is not None else None)},
        timeout=timeout)
    if isinstance(res, dict):
        if res.get("aborted_why") == "wrong_host":
            guard_host(page)
            raise WrongPage("清理上传件时页面离开白名单域名")
        if res.get("aborted_why") == "path_changed":
            raise CdpError("清理上传件期间页面路径发生变化，保留现场，未清理")
        if res.get("aborted"):
            raise CdpError("页面已不是可安全清理的未发首页，保留现场，未清理")
        if res.get("aborted_why") == "uploads_changed":
            raise CdpError("清理上传件期间附件列表发生变化，保留现场，未清理")
        return res.get("left", 0)
    return res


def attach_files(page, paths, timeout=180, expected_url_path=None, expected_uploads=None,
                 expected_dom_token=None):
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
    _require_url_path(page, expected_url_path, "上传附件")
    allowed_pre = list(expected_uploads) if expected_uploads is not None else []
    left = drop_uploads(
        page,
        allowed_names=allowed_pre,
        expected_dom_token=expected_dom_token,
        expected_url_path=expected_url_path,
    )
    if left:
        raise CdpError(f"输入框里有清不掉的遗留上传件（{left} 个），"
                       "拒绝在脏页面上提交——否则会把别人的文件一起发出去")
    want = len(paths)
    exts = [Path(p).suffix.lower() for p in paths]
    images_only = bool(exts) and all(e in _IMAGE_EXTS for e in exts)
    finder = _file_input_js(need_multiple=want > 1, images_only=images_only, required_exts=exts)
    _wait(page, "!!" + finder, "文件输入框就绪", min(30, timeout))
    guard_host(page)
    _require_url_path(page, expected_url_path, "上传附件")
    def _upload_guard():
        require_host_and_path(page, expected_url_path, "上传附件")
    want_path = _norm_url_path(expected_url_path) if expected_url_path is not None else None
    base_probe = _upload_probe(page, finder) or {}
    sel_info = base_probe.get("input")
    base_act = base_probe.get("activity_nodes", 0)
    page.set_file_input(
        finder, paths, guard=_upload_guard,
        expected_hosts=CHATGPT_HOSTS, expected_url_path=expected_url_path,
    )

    started = time.monotonic()
    deadline = started + timeout
    stable = last = max_seen = 0
    first_card_s = None
    retried = False
    diag_15s = None
    while time.monotonic() < deadline:
        time.sleep(1)
        _require_url_path(page, expected_url_path, "上传附件")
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
                _require_url_path(page, expected_url_path, "上传附件")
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
                    reset_res = page.call_fn(
                        "const _np = p => ((p || '/').replace(/\\/+$/, '') || '/');"
                        "if (ARG.hosts && !ARG.hosts.includes(location.host)) return {why: 'wrong_host'};"
                        "if (ARG.want_path && _np(location.pathname) !== ARG.want_path) return {why: 'path_changed', path: location.pathname};"
                        "const el = (" + finder + ");"
                        "if (!el) return {ok: false};"
                        "el.value = '';"
                        "return {ok: el.files.length === 0};",
                        {"hosts": sorted(CHATGPT_HOSTS), "want_path": want_path},
                        timeout=15,
                    )
                    if isinstance(reset_res, dict) and reset_res.get("why") == "wrong_host":
                        guard_host(page)
                        raise WrongPage("重置文件输入框期间页面离开白名单域名")
                    if isinstance(reset_res, dict) and reset_res.get("why") == "path_changed":
                        raise CdpError(f"重置文件输入框期间页面路径变为 {reset_res.get('path')}，与预期 {want_path} 不一致")
                    if isinstance(reset_res, dict) and reset_res.get("ok") and count_uploads(page) == 0:
                        guard_host(page)
                        _require_url_path(page, expected_url_path, "上传附件")
                        page.set_file_input(
                            finder, paths, guard=_upload_guard,
                            expected_hosts=CHATGPT_HOSTS, expected_url_path=expected_url_path,
                        )
                        retried = True
    else:
        raise CdpError(
            f"等待超时（{timeout}s）：上传件只就位 {last}/{want} 个"
            f"（input={sel_info}, retried={retried}, max_seen={max_seen}, "
            f"first_card_s={first_card_s}, diag15={diag_15s}）"
        )
    if last != want:
        raise CdpError(f"上传件数量对不上：就位 {last} 个，期望 {want} 个")

    _require_url_path(page, expected_url_path, "上传附件")
    got = verify_uploads(page, paths)
    return {"count": last, "names": got}


def count_chips(page):
    return page.evaluate("(() => {" + _CHIPS_JS + " return chips(); })()", timeout=20)


def drop_chips(page, root_only=False, clear_text=True, expected_text_sha256=None,
               expected_chips=None, expected_chip_ids=None, expected_chip_hashes=None,
               expected_chip_base_hashes=None, expected_chip_label_flags=None,
               expected_job_id=None, expected_dom_token=None, fallback_dom_token=None,
               expected_collapsed_hashes=None, expected_collapsed_text_sha256=None,
               expected_url_path=None, allow_any_handoff=False):
    """清掉输入框里遗留的附件。返回清完之后还剩几个。"""
    guard_host(page)
    _require_url_path(page, expected_url_path, "清理附件")
    state = page.call_fn(_DROP_CHIPS_JS, {
        "root_only": bool(root_only),
        "hosts": sorted(CHATGPT_HOSTS),
        "clear_text": bool(clear_text),
        "expected_sha256": expected_text_sha256,
        "empty_sha256": _EMPTY_SHA256,
        "expected_chips": expected_chips,
        "expected_chip_ids": expected_chip_ids,
        "expected_chip_hashes": expected_chip_hashes,
        "expected_chip_base_hashes": expected_chip_base_hashes,
        "expected_chip_label_flags": expected_chip_label_flags,
        "expected_job_id": expected_job_id,
        "expected_dom_token": expected_dom_token,
        "fallback_dom_token": fallback_dom_token,
        "expected_collapsed_hashes": expected_collapsed_hashes,
        "expected_collapsed_text_sha256": expected_collapsed_text_sha256,
        "expected_url_path": (_norm_url_path(expected_url_path) if expected_url_path is not None else None),
        "allow_any_handoff": bool(allow_any_handoff),
    }, timeout=60)
    if state.get("why") == "wrong_host":
        guard_host(page)
        raise WrongPage("清理附件时页面离开白名单域名")
    if state.get("why") == "path_changed":
        raise CdpError("清理附件期间页面路径发生变化，保留现场，未清理")
    if state.get("why") == "not_safe_root":
        raise CdpError("页面已不是可安全清理的未发首页，保留现场，未清理")
    if state.get("why") == "text_sha_mismatch":
        raise CdpError("清理附件前正文内容发生变化，保留现场，未清理")
    if state.get("why") == "clear_text_disabled":
        raise CdpError("文本卡片仅支持展开后清空且当前禁止清空正文，保留现场，未清理")
    if state.get("why") == "expand_disabled":
        raise CdpError("文本附件展开按钮已禁用，保留草稿，未清空正文")
    if state.get("why") == "chips_changed":
        raise CdpError("清理附件期间文本卡片发生变化或归属不匹配，保留现场，未清理")
    if state.get("why") == "composer_clear_failed":
        raise CdpError("输入框清空失败，保留残留内容；未粘贴、未发送")
    return state


def _parse_chip_ids(raw_chip_labels):
    """严格从每张粘贴文本卡片独占容器解析唯一预览标签；存在多个或格式不完整标签则拒认。"""
    out = []
    for candidates in raw_chip_labels or []:
        if not candidates or len(candidates) != 1:
            out.append(None)
            continue
        lbl = candidates[0]
        m = _HANDOFF_DRAFT_HEAD_RE.match(lbl)
        if m and (_HANDOFF_DRAFT_TS_RE.match(lbl) or f"CGH_RESULT_{m.group(1)}" in lbl):
            out.append(m.group(1))
        else:
            out.append(None)
    return out


def _inspect_draft_state_with_text(page):
    """内部版本：同时返回摘要快照（不含正文/预览原文）与当前输入框正文文本供核验。"""
    guard_host(page)
    state = page.evaluate("(() => {" + _TEXT_JS + _SYNC_SHA256_JS + _CHIPS_JS + _CHIP_LABELS_FN + _DOM_REFS_JS + _UPLOADS_JS + _MESSAGES_JS + """
        const r = _composer && _composer.getBoundingClientRect();
        return {root_path: location.pathname === '/',
                has_composer: !!r && r.width > 0 && r.height > 0,
                messages: _messageCount(),
                generating: !!(""" + _STOP_BTN + """),
                text: _logical().trim(), chips: chips(), uploads: _upNames(),
                chip_labels: _chipLabels(),
                chip_label_flags: _chipLabelFlags(),
                chip_hashes: _chipHashes(),
                chip_base_hashes: _chipBaseHashes(),
                dom_token: _saveDomRefs(_upBtns(), _chipBoxes().map(x => x.anchor))};
    })()""")
    text = state.pop("text")
    raw_labels = state.pop("chip_labels", [])
    state["text_len"] = len(text)
    state["text_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    state["chip_ids"] = _parse_chip_ids(raw_labels)
    state["chip_label_flags"] = state.get("chip_label_flags") or [bool(c) for c in raw_labels]
    state["chip_base_hashes"] = state.get("chip_base_hashes") or []
    return state, text


def inspect_draft_state(page):
    """在单次原子 JS 读取未发送现场及卡片归属编号；正文与预览只返回哈希与编号，不存原文。"""
    return _inspect_draft_state_with_text(page)[0]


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


def _collapsed_same_handoff(state, snap, job_id):
    """检查页上内联草稿是否在等待/重试期间被 ChatGPT 自动折叠成同一作业的粘贴卡片。"""
    if not job_id or not snap:
        return False
    return (snap.get("chips") == 0 and bool(snap.get("text_len"))
            and state.get("chips") == 1 and state.get("text_len") == 0
            and state.get("uploads") == snap.get("uploads")
            and state.get("chip_ids") == [job_id])


def _uploads_match_expected(uploads, expected_uploads):
    if expected_uploads is None:
        return True
    if not expected_uploads:
        return not uploads
    missing, extra = _match_upload_names(expected_uploads, uploads)
    return not missing and not extra


_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


def _is_unlabelled_to_job_upgrade(cur_chips, cur_ids, exp_chips, exp_ids, exp_label_flags, job_id,
                                  cur_base_hashes=None, exp_base_hashes=None, allow_any_handoff=False):
    if cur_chips != 1 or exp_chips != 1 or exp_ids != [None]:
        return False
    if exp_label_flags not in (None, [False]):
        return False
    if not cur_ids or len(cur_ids) != 1 or cur_ids[0] is None:
        return False
    if job_id:
        if cur_ids[0] != job_id:
            return False
    elif not allow_any_handoff:
        return False
    if exp_base_hashes is not None and cur_base_hashes is not None and cur_base_hashes != exp_base_hashes:
        return False
    return True


def _same_trusted_snapshot(state, snap, job_id):
    if not snap:
        return False
    keys = ("root_path", "has_composer", "messages", "generating",
            "chips", "uploads", "text_len", "text_sha256")
    if any(state.get(k) != snap.get(k) for k in keys):
        return False
    pre_clean = bool(snap.get("pre_clean"))
    eff_job_id = snap.get("handoff_id") if pre_clean else job_id
    allow_any = pre_clean and not snap.get("handoff_id")
    upgraded = _is_unlabelled_to_job_upgrade(
        state.get("chips"), state.get("chip_ids"),
        snap.get("chips"), snap.get("chip_ids"),
        snap.get("chip_label_flags"), eff_job_id,
        cur_base_hashes=state.get("chip_base_hashes"),
        exp_base_hashes=snap.get("chip_base_hashes"),
        allow_any_handoff=allow_any,
    )
    if upgraded:
        return True
    if state.get("chips") and not pre_clean:
        if snap.get("chip_ids") == [None] and state.get("chip_ids") == [None]:
            return ("chip_hashes" not in snap) or (state.get("chip_hashes") == snap.get("chip_hashes"))
        return bool(job_id) and state.get("chips") == 1 and state.get("chip_ids") == [job_id] and (
            "chip_hashes" not in snap or state.get("chip_hashes") == snap.get("chip_hashes")
        )
    if pre_clean:
        if state.get("chip_ids") != snap.get("chip_ids"):
            return False
        if "chip_hashes" in snap and state.get("chip_hashes") != snap.get("chip_hashes"):
            return False
    elif state.get("chips") and "chip_hashes" in snap:
        if state.get("chip_hashes") != snap.get("chip_hashes"):
            return False
    return True


def reuse_pending_chat(pending, timeout=PAGE_TIMEOUT, job_id=None, expected_uploads=None):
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
        snap = pending.get("snapshot")
        if snap and snap.get("pre_clean"):
            uploads_ok = (state.get("uploads") or []) == (snap.get("uploads") or [])
        elif snap and snap.get("uploads"):
            uploads_ok = _uploads_match_expected(state.get("uploads") or [], expected_uploads)
        else:
            uploads_ok = not (state.get("uploads") or [])
        collapse_id = snap.get("handoff_id") if (snap and snap.get("pre_clean")) else job_id
        matches = blank_draft(state) or (
            uploads_ok and (
                _same_trusted_snapshot(state, snap, job_id)
                or _collapsed_same_handoff(state, snap, collapse_id)
            )
        )
        if not safe or not matches:
            raise CdpError(f"待确认页面 {target_id} 已改变或无法核验，保留现场；未清理、未另开页面")
        page._reused_dom_token = state.get("dom_token")
        page._reused_dom_has_chips = bool(state.get("chips"))
        page._reused_collapsed_chip_hashes = state.get("chip_hashes") if state.get("chips") else None
        return page, target_id
    except Exception:
        if page:
            page.close()
        raise


def clear_verified_draft(page, expected_job_id=None, expected_uploads=None,
                         expected_text_sha256=None, expected_chips=None,
                         expected_chip_ids=None, expected_chip_hashes=None,
                         expected_chip_base_hashes=None,
                         expected_chip_label_flags=None,
                         expected_dom_token=None,
                         expected_collapsed_text_sha256=None,
                         expected_url_path=None,
                         allow_any_handoff=False):
    """调用方已经核验归属；每步删除前分阶段原子复核仍为安全未发首页及本作业内容归属。"""
    def _require_safe_root(stage="initial"):
        guard_host(page)
        _require_url_path(page, expected_url_path, "清理草稿")
        st = inspect_draft_state(page)
        if not safe_root_draft(st):
            raise CdpError("页面已不是可安全清理的未发首页，保留现场，未清理")
        if blank_draft(st):
            return st
        if stage == "initial":
            if expected_uploads is not None and not _uploads_match_expected(st.get("uploads") or [], expected_uploads):
                raise CdpError("已核验草稿的上传件在清理前发生改变，保留现场，未清理")
        elif st.get("uploads"):
            raise CdpError("已核验草稿在清空上传件后仍有残留上传件，保留现场，未清理")
        if stage in {"initial", "after_uploads"}:
            if st.get("chips"):
                if expected_chips is not None:
                    upgraded = _is_unlabelled_to_job_upgrade(
                        st.get("chips"), st.get("chip_ids"),
                        expected_chips, expected_chip_ids,
                        expected_chip_label_flags, expected_job_id,
                        cur_base_hashes=st.get("chip_base_hashes"),
                        exp_base_hashes=expected_chip_base_hashes,
                        allow_any_handoff=allow_any_handoff,
                    )
                    exact_ok = (
                        st.get("chips") == expected_chips
                        and (upgraded or (
                            (expected_chip_ids is None or st.get("chip_ids") == expected_chip_ids)
                            and (expected_chip_hashes is None or st.get("chip_hashes") == expected_chip_hashes)
                        ))
                    )
                    collapsed_ok = (
                        bool(expected_job_id) and expected_chips == 0
                        and expected_text_sha256 not in (None, _EMPTY_SHA256)
                        and st.get("chips") == 1 and st.get("text_len") == 0
                        and st.get("chip_ids") == [expected_job_id]
                    )
                    if not (exact_ok or collapsed_ok):
                        raise CdpError("已核验草稿的文本附件卡片数量或归属不匹配，保留现场，未清理")
                elif expected_job_id and (st.get("chips") != 1 or st.get("chip_ids") != [expected_job_id]):
                    raise CdpError("已核验草稿的文本附件卡片归属不匹配，保留现场，未清理")
            if st.get("text_len"):
                if expected_text_sha256 is None or st.get("text_sha256") != expected_text_sha256:
                    raise CdpError("已核验草稿的正文内容哈希在清理前发生改变或未核验，保留现场，未清理")
            elif expected_text_sha256 not in (None, _EMPTY_SHA256) and not st.get("chips"):
                raise CdpError("已核验草稿的正文在清理前消失，保留现场，未清理")
        else:
            if st.get("chips"):
                raise CdpError("已核验草稿在清空卡片后仍有残留卡片，保留现场，未清理")
            if st.get("text_len"):
                if expected_text_sha256 is None or st.get("text_sha256") != expected_text_sha256:
                    raise CdpError("已核验草稿的正文在清理卡片期间发生变化或未核验，保留现场，未清理")
        return st

    st0 = _require_safe_root("initial")
    if blank_draft(st0):
        return st0
    root_dom_token = expected_dom_token or st0.get("dom_token")
    collapsed_ref_hashes = getattr(page, "_reused_collapsed_chip_hashes", None) if st0.get("chips") else None
    if (collapsed_ref_hashes is not None and expected_chips == 0
            and st0.get("chips") and st0.get("chip_hashes") != collapsed_ref_hashes):
        raise CdpError("已核验折叠草稿的卡片摘要在清理前发生改变，保留现场，未清理")
    if drop_uploads(page, root_only=True, allowed_names=st0.get("uploads"),
                    expected_dom_token=root_dom_token, expected_url_path=expected_url_path):
        raise CdpError("已核验草稿的上传件未清空，已停止")
    st1 = _require_safe_root("after_uploads")
    if blank_draft(st1):
        return st1
    collapsed_now = (
        bool(expected_job_id) and expected_chips == 0
        and expected_text_sha256 not in (None, _EMPTY_SHA256)
        and st1.get("chips") == 1 and st1.get("text_len") == 0
        and st1.get("chip_ids") == [expected_job_id]
    )
    if collapsed_now and st0.get("chips") and st1.get("chip_hashes") != st0.get("chip_hashes"):
        raise CdpError("已核验折叠草稿在清理上传件后卡片摘要发生改变，保留现场，未清理")
    upgraded_now = _is_unlabelled_to_job_upgrade(
        st1.get("chips"), st1.get("chip_ids"),
        expected_chips, expected_chip_ids,
        expected_chip_label_flags, expected_job_id,
        cur_base_hashes=st1.get("chip_base_hashes"),
        exp_base_hashes=expected_chip_base_hashes,
        allow_any_handoff=allow_any_handoff,
    )
    eff_drop_job = ((st1.get("chip_ids") or [None])[0]
                    if (upgraded_now and not expected_job_id)
                    else expected_job_id)
    chip_drop_sha = _EMPTY_SHA256 if collapsed_now else expected_text_sha256
    drop_dom_token = root_dom_token
    fallback_dom_token = (st0.get("dom_token") if st0.get("chips") else st1.get("dom_token")) if collapsed_now else None
    expected_collapsed_hashes = (collapsed_ref_hashes or st0.get("chip_hashes") or st1.get("chip_hashes")) if collapsed_now else None
    eff_collapsed_sha = (
        expected_collapsed_text_sha256
        if expected_collapsed_text_sha256
        else (expected_text_sha256 if (collapsed_now and expected_text_sha256 not in (None, _EMPTY_SHA256)) else None)
    )
    drop_args = dict(
        expected_chips=(expected_chips if expected_chips is not None else (0 if collapsed_now else st1.get("chips"))),
        expected_chip_ids=(st1.get("chip_ids") if upgraded_now else expected_chip_ids),
        expected_chip_hashes=(st1.get("chip_hashes") if upgraded_now else expected_chip_hashes),
        expected_chip_base_hashes=(st1.get("chip_base_hashes") if upgraded_now else expected_chip_base_hashes),
        expected_chip_label_flags=(st1.get("chip_label_flags") if upgraded_now else expected_chip_label_flags),
        expected_job_id=eff_drop_job,
        expected_dom_token=drop_dom_token,
        fallback_dom_token=fallback_dom_token,
        expected_collapsed_hashes=expected_collapsed_hashes,
        expected_collapsed_text_sha256=eff_collapsed_sha,
        expected_url_path=expected_url_path,
        allow_any_handoff=allow_any_handoff,
    )
    if st1.get("chips"):
        if st1.get("text_len"):
            try:
                if drop_chips(page, root_only=True, clear_text=False,
                              expected_text_sha256=chip_drop_sha, **drop_args).get("chips"):
                    raise CdpError("已核验草稿的文本附件未清空，已停止")
            except CdpError as exc:
                if "当前禁止清空正文" not in str(exc):
                    raise
                _paste(page, "", clear=True, root_only=True, expected_text_sha256=chip_drop_sha,
                       expected_url_path=expected_url_path,
                       clear_guard={
                           "expected_chips": st1.get("chips"),
                           "expected_chip_hashes": st1.get("chip_hashes"),
                           "require_enabled_expand": True,
                       })
                st1b = _require_safe_root("after_uploads")
                if blank_draft(st1b):
                    return st1b
                if st1b.get("text_len"):
                    raise CdpError("已核验草稿的内联正文未清空，已停止")
                if drop_chips(page, root_only=True, clear_text=True,
                              expected_text_sha256=_EMPTY_SHA256,
                              expected_chips=st1b.get("chips"),
                              expected_chip_ids=st1b.get("chip_ids"),
                              expected_chip_hashes=st1b.get("chip_hashes"),
                              expected_chip_base_hashes=st1b.get("chip_base_hashes"),
                              expected_chip_label_flags=st1b.get("chip_label_flags"),
                              expected_job_id=eff_drop_job,
                              expected_dom_token=drop_dom_token,
                              fallback_dom_token=fallback_dom_token,
                              expected_collapsed_hashes=expected_collapsed_hashes,
                              expected_collapsed_text_sha256=eff_collapsed_sha,
                              expected_url_path=expected_url_path,
                              allow_any_handoff=allow_any_handoff).get("chips"):
                    raise CdpError("已核验草稿的文本附件未清空，已停止")
        else:
            if drop_chips(page, root_only=True, clear_text=True,
                          expected_text_sha256=(expected_text_sha256 if collapsed_now else _EMPTY_SHA256),
                          **drop_args).get("chips"):
                raise CdpError("已核验草稿的文本附件未清空，已停止")
    st2 = _require_safe_root("after_chips")
    if blank_draft(st2):
        return st2
    _paste(page, "", clear=True, root_only=True, expected_text_sha256=chip_drop_sha,
           expected_url_path=expected_url_path)
    st_end = inspect_draft_state(page)
    if not blank_draft(st_end):
        raise CdpError("已核验草稿未完全清空，已停止")
    return st_end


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


def _paste(page, text, clear, budget=20000, timeout=90, root_only=False,
           require_settled=False, expected_text_sha256=None,
           require_empty_before=False, expected_url_path=None,
           clear_guard=None):
    guard_host(page)
    _require_url_path(page, expected_url_path, "正文注入")
    got = page.call_fn(_PASTE_JS, {
        "text": text,
        "clear": clear,
        "budget": budget,
        "root_only": bool(root_only),
        "hosts": sorted(CHATGPT_HOSTS),
        "expected_sha256": expected_text_sha256,
        "require_empty_before": bool(require_empty_before),
        "expected_url_path": (_norm_url_path(expected_url_path) if expected_url_path is not None else None),
        "clear_guard": clear_guard,
    }, timeout=timeout)
    if not got.get("ok"):
        if got.get("why") == "wrong_host":
            guard_host(page)
            raise WrongPage("正文注入时页面离开白名单域名")
        if got.get("why") == "not_safe_root":
            raise CdpError("页面已不是可安全清理的未发首页，保留现场，未清理")
        if got.get("why") == "path_changed":
            raise CdpError("正文注入期间页面路径发生变化，保留现场，未继续注入")
        if got.get("why") == "draft_not_empty":
            raise CdpError("输入框在注入前出现未预期草稿，保留现场，未清理")
        if got.get("why") == "text_sha_mismatch":
            raise CdpError("清空草稿前正文内容发生变化，保留现场，未清理")
        if got.get("why") == "chips_changed":
            raise CdpError("清空草稿前文本附件卡片发生变化，保留现场，未清理")
        if got.get("why") == "expand_disabled":
            raise CdpError("文本附件展开按钮已禁用或缺失，保留草稿，未清空正文")
        if got.get("why") == "composer_clear_failed":
            raise CdpError("输入框清空失败，保留残留内容；未粘贴、未发送")
        raise CdpError(f"正文注入失败：{got.get('why')}")
    if got.get("msgs_delta"):
        raise CdpError(
            f"正文注入过程中冒出了 {got['msgs_delta']} 条新消息，疑似提前发送，已停止")
    if require_settled and not got.get("settled"):
        raise CdpError(
            f"正文注入在 {budget}ms 预算内未稳定（len={got.get('len')}, "
            f"chips={got.get('chips_before')}→{got.get('chips_after')}），已停止"
        )
    return got


_URL_HOST_ONLY_RE = re.compile(r"^https?://[A-Za-z0-9](?:[A-Za-z0-9.:-]*[A-Za-z0-9])?(?::\d+)?/?$")

_SECRET_KEY_RE = re.compile(
    r"(?i)^[a-z0-9_.\s-]*(?:set-)?cookie2?$|"
    r"^(?:proxy-)?authorization$|^x-auth-[a-z0-9-]+$|"
    r"^[a-z0-9_.-]*(?:token|secret|password|passwd|api[_-]?key|session[_-]?id|auth(?:_?key)?)$",
    re.IGNORECASE,
)

_SECRET_LABEL_PREFIX_RE = re.compile(
    r"^(?:(?:set-)?cookie2?|(?:proxy-)?authorization|x-auth-[a-z0-9-]+|"
    r"[a-z0-9_.-]*(?:token|secret|password|passwd|api[_-]?key|session[_-]?id|auth(?:_?key)?))\s*[:=]\s*$",
    re.IGNORECASE,
)

_SECRET_PATTERNS = (
    re.compile(
        r'(?:\\?["\'])\b(?:set-)?cookie2?\b(?:\\?["\'])\s*[:=]\s*'
        r'(?:\\"(?:\\\\\\"|\\\\[^"\\]|\\(?!")|\\(?=$)|[^"\\])*(?:\\"|$)|"(?:\\(?:.|(?=$))|[^"\\])*(?:"|$)|\'(?:\\(?:.|(?=$))|[^\'\\])*(?:\'|$))'
        r'|\b(?:set-)?cookie2?\s*[:=]\s*'
        r'(?:"(?:\\(?:.|(?=$))|[^"\\])*(?:"|$)|\'(?:\\(?:.|(?=$))|[^\'\\])*(?:\'|$)'
        r'|[^\s;\r\n=,}]+(?:\s*=\s*[^;\r\n}]*)?(?:\s*;\s*[^\s=;\r\n}]+(?:\s*=\s*[^;\r\n}]*)?)*)',
        re.IGNORECASE,
    ),
    re.compile(
        r'(?:\\?["\'])?\b(?:(?:proxy-)?authorization|x-auth-[a-z0-9-]+)\b(?:\\?["\'])?\s*[:=]\s*'
        r'(?:\\"(?:\\\\\\"|\\\\[^"\\]|\\(?!")|\\(?=$)|[^"\\])*(?:\\"|$)'
        r'|"(?:\\(?:.|(?=$))|[^"\\])*(?:"|$)'
        r'|\'(?:\\(?:.|(?=$))|[^\'\\])*(?:\'|$)'
        r'|(?:[A-Za-z0-9._+-]+\s+)?'
        r'(?:[A-Za-z0-9_.-]+\s*=\s*(?:"(?:\\(?:.|(?=$))|[^"\\])*(?:"|$)|\'(?:\\(?:.|(?=$))|[^\'\\])*(?:\'|$)|[^\s,\]}\r\n]+)'
        r'(?:\s*,\s*[A-Za-z0-9_.-]+\s*=\s*(?:"(?:\\(?:.|(?=$))|[^"\\])*(?:"|$)|\'(?:\\(?:.|(?=$))|[^\'\\])*(?:\'|$)|[^\s,\]}\r\n]+))*'
        r'|[^\s;,\]}"\'\r\n]+(?:\s+[^\s;,\]}"\'\r\n]+)?))',
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:bearer|basic)\s+(?!\[REDACTED(?:_AUTH)?\])[A-Za-z0-9._~+/=-]{6,}", re.IGNORECASE),
    re.compile(
        r'(?:\\?["\'])?\b([a-z0-9_.-]*(?:token|secret|password|passwd|api[_-]?key|session[_-]?id|auth(?:_?key)?))(?:\\?["\'])?\s*[:=]\s*'
        r'(?:\\"(?:\\\\\\"|\\\\[^"\\]|\\(?!")|\\(?=$)|[^"\\])*(?:\\"|$)'
        r'|"(?:\\(?:.|(?=$))|[^"\\])*(?:"|$)'
        r'|\'(?:\\(?:.|(?=$))|[^\'\\])*(?:\'|$)'
        r'|(?!\[REDACTED(?:_AUTH)?\])[^\s,&#\]}"\'\r\n]+)',
        re.IGNORECASE,
    ),
    re.compile(r"\beyJ[A-Za-z0-9_-]{6,}(?:\.[A-Za-z0-9._-]*)*"),
    re.compile(r"\b(?:sk|rk|pk)-(?:proj-|live-|test-)?[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b"),
)


_QUERY_PARAM_RE = re.compile(
    r'([?&])([A-Za-z0-9_.%~-]+)\s*=\s*'
    r'((?:\\"(?:\\\\\\"|\\\\[^"\\]|\\(?!")|[^"\\])*(?:\\"|$)'
    r'|"(?:\\.|[^"\\])*(?:"|$)'
    r'|\'(?:\\.|[^\'\\])*(?:\'|$)'
    r'|[^\s&#"\'`\\}]*))',
    re.IGNORECASE,
)
_QUERY_SECRET_KEY_RE = re.compile(
    r"^(?:[a-z0-9_.-]*(?:token|secret|password|passwd|api[_-]?key|session(?:[_-]?id)?|auth(?:_?key)?|sig(?:nature)?|credential)|code|x-amz-(?:security-token|signature|credential)|(?:set-)?cookie2?)$",
    re.IGNORECASE,
)


def _redact_query_match(m):
    raw_key = m.group(2)
    try:
        dec_key = unquote(raw_key)
    except Exception:
        dec_key = raw_key
    if not _QUERY_SECRET_KEY_RE.match(dec_key):
        return m.group(0)
    raw_val = m.group(3) or ""
    if raw_val.startswith("[REDACTED") or m.string.startswith("[REDACTED", m.end()):
        return m.group(0)
    # 仅当同一 URL token 前缀存在未闭合 '(' 或 '[' 时保留末尾对应的平衡闭合分隔符
    prefix_ctx = m.string[max(0, m.start() - 160):m.start()]
    last_sep = max(prefix_ctx.rfind(ch) for ch in (" ", "\t", "\r", "\n", '"', "'", "<"))
    url_prefix = prefix_ctx[last_sep + 1:]
    open_parens = max(0, url_prefix.count("(") - url_prefix.count(")"))
    open_brackets = max(0, url_prefix.count("[") - url_prefix.count("]"))
    suffix_chars = []
    pos = len(raw_val)
    while pos > 0:
        ch = raw_val[pos - 1]
        if ch == ")" and open_parens > 0:
            open_parens -= 1
            suffix_chars.append(ch)
            pos -= 1
        elif ch == "]" and open_brackets > 0:
            open_brackets -= 1
            suffix_chars.append(ch)
            pos -= 1
        else:
            break
    suffix = "".join(reversed(suffix_chars))
    return f"{m.group(1)}{raw_key}=[REDACTED]{suffix}"


def _redact_secrets(s):
    out = str(s or "")
    out = _QUERY_PARAM_RE.sub(_redact_query_match, out)
    out = _SECRET_PATTERNS[0].sub("Cookie: [REDACTED]", out)
    out = _SECRET_PATTERNS[1].sub("[REDACTED_AUTH]", out)
    out = _SECRET_PATTERNS[2].sub("[REDACTED_AUTH]", out)
    out = _SECRET_PATTERNS[3].sub(r"\1=[REDACTED]", out)
    for pat in _SECRET_PATTERNS[4:]:
        out = pat.sub("[REDACTED]", out)
    return out


_AUTH_HEADER_PREFIX_RE = re.compile(
    r"^\s*(?:(?:proxy-)?authorization|x-auth-[a-z0-9-]+)\s*:?\s*$",
    re.IGNORECASE,
)
_AUTH_HEADER_WITH_SCHEME_RE = re.compile(
    r"^\s*(?:(?:proxy-)?authorization|x-auth-[a-z0-9-]+)\s*[:=]\s*"
    r"(?:bearer|basic|token|digest|aws4-hmac-sha256|signature|hmac|negotiate|oauth|apikey)\s*$",
    re.IGNORECASE,
)
_AUTH_SCHEME_WORD_RE = re.compile(
    r"^(?:bearer|basic|token|digest|aws4-hmac-sha256|signature|hmac|negotiate|oauth|apikey)$",
    re.IGNORECASE,
)
_AX_SAFE_META_TYPES = frozenset({
    "string", "computedString", "idref", "idrefList", "node", "nodeList",
    "attribute", "contents", "relatedElement", "placeholder", "title", "style",
    "integer", "number", "boolean", "token", "tokenList",
})
_AX_SAFE_ID_KEYS = frozenset({"nodeId", "backendDOMNodeId", "parentId", "frameId"})
_IGNORE_BAG_TOKENS = frozenset({
    "[REDACTED]", "[REDACTED_AUTH]", "Cookie:", "Authorization:",
    "Bearer", "Basic", "Token", "Digest", "Signature", "true", "false", "null", "none",
})


def _collect_secret_tokens(val, bag):
    if bag is None or not isinstance(val, str):
        return
    s = val.strip()
    if len(s) < 5 or s in _IGNORE_BAG_TOKENS or s.startswith("[REDACTED"):
        return
    if _AUTH_HEADER_PREFIX_RE.match(s) or _AUTH_HEADER_WITH_SCHEME_RE.match(s) or _AUTH_SCHEME_WORD_RE.match(s) or _SECRET_LABEL_PREFIX_RE.match(s):
        return
    bag.add(s)
    m_scheme = re.match(r"^(?:bearer|basic|token|digest|hmac|oauth|apikey)\s+(.+)$", s, re.I)
    if m_scheme:
        tok = m_scheme.group(1).strip()
        if len(tok) >= 5 and tok not in _IGNORE_BAG_TOKENS:
            bag.add(tok)
        first_tok = tok.split()[0] if tok else ""
        if len(first_tok) >= 5 and first_tok not in _IGNORE_BAG_TOKENS and not _AUTH_SCHEME_WORD_RE.match(first_tok):
            bag.add(first_tok)


def _ax_text(v):
    if isinstance(v, str):
        return v
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return str(v)
    if isinstance(v, dict):
        for k in ("value", "computedString", "text", "name", "key"):
            if k in v:
                t = _ax_text(v[k])
                if t:
                    return t
        return ""
    return ""


def _force_redact(obj, secret_bag=None):
    if isinstance(obj, str):
        if obj.strip():
            _collect_secret_tokens(obj, secret_bag)
            return "[REDACTED]"
        return obj
    if isinstance(obj, (int, float)) and not isinstance(obj, bool):
        return "[REDACTED]"
    if isinstance(obj, list):
        return [_force_redact(v, secret_bag=secret_bag) for v in obj]
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k == "type" and isinstance(v, str) and v in _AX_SAFE_META_TYPES:
                out[k] = v
            elif k in _AX_SAFE_ID_KEYS and isinstance(v, int) and not isinstance(v, bool):
                out[k] = v
            else:
                out[k] = _force_redact(v, secret_bag=secret_bag)
        return out
    return obj


def _label_has_sources(v):
    if not isinstance(v, dict) or "sources" not in v:
        return False
    for k in ("value", "computedString", "text"):
        lbl = _ax_text(v.get(k)).strip()
        if not lbl:
            continue
        if (
            _AUTH_HEADER_PREFIX_RE.match(lbl)
            or _AUTH_HEADER_WITH_SCHEME_RE.match(lbl)
            or _SECRET_LABEL_PREFIX_RE.match(lbl)
            or _SECRET_KEY_RE.match(lbl.rstrip(":"))
            or _redact_secrets(lbl) != lbl
        ):
            return True
    return False


def _scrub_bag_leaves(obj, secret_bag, parent_key=None):
    if not secret_bag:
        return obj
    if isinstance(obj, str):
        if parent_key in _AX_SAFE_ID_KEYS or parent_key == "type":
            return obj
        out = obj
        for tok in sorted(secret_bag, key=len, reverse=True):
            if tok in out:
                out = out.replace(tok, "[REDACTED]")
        return out
    if isinstance(obj, list):
        return [_scrub_bag_leaves(v, secret_bag, parent_key=parent_key) for v in obj]
    if isinstance(obj, dict):
        return {k: _scrub_bag_leaves(v, secret_bag, parent_key=k) for k, v in obj.items()}
    return obj


def _redact_obj(obj, parent_key=None, secret_bag=None):
    top_level = secret_bag is None
    if top_level:
        secret_bag = set()
    res = _redact_obj_inner(obj, parent_key=parent_key, secret_bag=secret_bag)
    if top_level and secret_bag:
        res = _scrub_bag_leaves(res, secret_bag)
    return res


def _redact_obj_inner(obj, parent_key=None, secret_bag=None):
    if isinstance(obj, str):
        if parent_key and _SECRET_KEY_RE.match(str(parent_key).strip()):
            if obj.strip():
                _collect_secret_tokens(obj, secret_bag)
                return "[REDACTED]"
            return obj
        red = _redact_secrets(obj)
        if red != obj:
            _collect_secret_tokens(obj, secret_bag)
            for m_hdr in re.finditer(r"(?i)\b(?:(?:proxy-)?authorization|x-auth-[a-z0-9-]+)\s*[:=]\s*([^\r\n]+)", obj):
                _collect_secret_tokens(m_hdr.group(1), secret_bag)
            for pat in _SECRET_PATTERNS:
                for mm in pat.finditer(obj):
                    if mm.lastindex:
                        _collect_secret_tokens(mm.group(mm.lastindex), secret_bag)
                    _collect_secret_tokens(mm.group(0), secret_bag)
        return red
    if isinstance(obj, list):
        out = []
        redact_mode = None
        forced_node_ids = set()
        for item in obj:
            if isinstance(item, dict) and item.get("nodeId") in forced_node_ids:
                for cid in (item.get("childIds") or []):
                    forced_node_ids.add(cid)
                out.append(_force_redact(item, secret_bag=secret_bag))
                continue
            if redact_mode is not None:
                txt = _ax_text(item).strip()
                if not txt:
                    out.append(_redact_obj_inner(item, secret_bag=secret_bag))
                    continue
                if isinstance(item, dict):
                    has_named_kv_cur = ("name" in item or "key" in item)
                    cur_lbl = (_ax_text(item.get("name")) or _ax_text(item.get("key"))).strip() if has_named_kv_cur else txt
                    cur_val = _ax_text(item.get("value")).strip() if has_named_kv_cur else ""
                else:
                    cur_lbl, cur_val = txt, ""
                if not cur_val and (_AUTH_HEADER_PREFIX_RE.match(cur_lbl) or _SECRET_LABEL_PREFIX_RE.match(cur_lbl)):
                    out.append(_redact_obj_inner(item, secret_bag=secret_bag))
                    continue
                if isinstance(item, dict):
                    for cid in (item.get("childIds") or []):
                        forced_node_ids.add(cid)
                out.append(_force_redact(item, secret_bag=secret_bag))
                if _AUTH_SCHEME_WORD_RE.match(txt):
                    redact_mode = "secret_next"
                else:
                    redact_mode = None
                continue
            red = _redact_obj_inner(item, secret_bag=secret_bag)
            out.append(red)
            if isinstance(item, dict):
                if red != item:
                    for cid in (item.get("childIds") or []):
                        forced_node_ids.add(cid)
                has_named_kv = ("name" in item or "key" in item)
                nm = (_ax_text(item.get("name")) or _ax_text(item.get("key"))).strip() if has_named_kv else _ax_text(item).strip()
                val_s = _ax_text(item.get("value")).strip() if has_named_kv else ""
                if nm and not val_s:
                    if _AUTH_HEADER_WITH_SCHEME_RE.match(nm):
                        redact_mode = "secret_next"
                    elif _AUTH_HEADER_PREFIX_RE.match(nm):
                        redact_mode = "auth_pending"
                    elif _SECRET_LABEL_PREFIX_RE.match(nm) or _SECRET_KEY_RE.match(nm.rstrip(":")):
                        redact_mode = "secret_next"
                elif nm and val_s and _AUTH_HEADER_PREFIX_RE.match(nm) and _AUTH_SCHEME_WORD_RE.match(val_s):
                    redact_mode = "secret_next"
            elif isinstance(item, str):
                txt = item.strip()
                if _AUTH_HEADER_WITH_SCHEME_RE.match(txt):
                    redact_mode = "secret_next"
                elif _AUTH_HEADER_PREFIX_RE.match(txt):
                    redact_mode = "auth_pending"
                elif (_SECRET_LABEL_PREFIX_RE.match(txt) or _SECRET_KEY_RE.match(txt.rstrip(":"))):
                    redact_mode = "secret_next"
        return out
    if isinstance(obj, dict):
        is_kv = False
        nm = (_ax_text(obj.get("name")) or _ax_text(obj.get("key"))).strip()
        if nm and (_SECRET_KEY_RE.match(nm.rstrip(":")) or _SECRET_LABEL_PREFIX_RE.match(nm) or _AUTH_HEADER_WITH_SCHEME_RE.match(nm)):
            is_kv = True
        lbl_src = _label_has_sources(obj)
        out = {}
        for k, v in obj.items():
            if _SECRET_KEY_RE.match(str(k).strip()):
                out[k] = _force_redact(v, secret_bag=secret_bag)
            elif is_kv and k in ("value", "computedString", "text", "sources"):
                out[k] = _force_redact(v, secret_bag=secret_bag)
            elif (lbl_src or is_kv) and k == "sources":
                out[k] = _force_redact(v, secret_bag=secret_bag)
            elif is_kv and k == "name" and isinstance(v, dict) and "sources" in v:
                nv = {}
                for nk, nvv in v.items():
                    nv[nk] = _force_redact(nvv, secret_bag=secret_bag) if nk == "sources" else _redact_obj_inner(nvv, parent_key=nk, secret_bag=secret_bag)
                out[k] = nv
            else:
                out[k] = _redact_obj_inner(v, parent_key=k, secret_bag=secret_bag)
        return out
    return obj


def _is_url_host_delete(norm_exp, i1, i2):
    seg = norm_exp[i1:i2]
    ltrim = len(seg) - len(seg.lstrip())
    rtrim = len(seg) - len(seg.rstrip())
    core = seg.strip()
    if not _URL_HOST_ONLY_RE.match(core):
        return False
    core_start = i1 + ltrim
    core_end = i2 - rtrim
    if core_start > 0:
        prev = norm_exp[core_start - 1]
        if re.match(r"[\w.:/@%+-]", prev, re.UNICODE) or unicodedata.category(prev).startswith("M"):
            return False
    m_tok = re.match(r"\S+", norm_exp[core_start:])
    if m_tok:
        raw_tok = m_tok.group(0)
        try:
            parsed = urlsplit(raw_tok)
            port = parsed.port
        except ValueError:
            return False
        if parsed.username is not None or parsed.password is not None:
            return False
        if ":" in parsed.netloc and (port is None or not (1 <= port <= 65535) or parsed.netloc.count(":") != 1):
            return False
        if not parsed.scheme or core.rstrip("/") != f"{parsed.scheme}://{parsed.netloc}":
            return False
    if not core.endswith("/"):
        rest_after = norm_exp[core_end:]
        nxt = rest_after[:1]
        if nxt and not (nxt.isspace() or nxt in "/?#"):
            return False
    return True


def _normalize_injected_text(s):
    return re.sub(r"\s+", " ", (s or "").replace("\r\n", "\n")).strip()


def _preserve_space_norm(s):
    out = (s or "").replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ").replace("\u200b", "").replace("\ufeff", "")
    out = re.sub(r"[ \t]+\n", "\n", out)
    out = re.sub(r"\n{2,}", "\n", out)
    return out.strip()


def _content_matches_injected(got_text, expected_text, expected_job_id=None):
    exact_got = _preserve_space_norm(got_text)
    exact_exp = _preserve_space_norm(expected_text)
    if exact_got == exact_exp:
        return True
    if ("http://" in expected_text or "https://" in expected_text) and exact_exp:
        tol = max(8, int(len(expected_text) * 0.002))
        if abs(len(got_text) - len(expected_text)) <= tol:
            sm = difflib.SequenceMatcher(None, exact_exp, exact_got, autojunk=False)
            opcodes = sm.get_opcodes()
            if all(tag == "equal" or (tag == "delete" and _is_url_host_delete(exact_exp, i1, i2))
                   for tag, i1, i2, _j1, _j2 in opcodes):
                if expected_job_id and (
                    f"# Handoff {expected_job_id}" not in got_text
                    or f"CGH_RESULT_{expected_job_id}" not in got_text
                    or f"CGH_END_{expected_job_id}" not in got_text
                ):
                    return False
                return True
    return False


def inject(page, text, tail=None, expected_job_id=None, require_clean=False,
           expected_url_path=None):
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
    _require_url_path(page, expected_url_path, "正文注入")
    text = text.strip()
    pre = inspect_draft_state(page)
    if require_clean:
        if pre.get("chips") or pre.get("text_len"):
            raise CdpError(
                f"清空草稿后输入框仍非空（正文 {pre.get('text_len')} 字，卡片 {pre.get('chips')} 个），"
                "拒绝在不干净页面上注入"
            )
    else:
        left = drop_chips(
            page,
            root_only=False,
            clear_text=True,
            expected_text_sha256=pre["text_sha256"],
            expected_chips=pre["chips"],
            expected_chip_ids=pre["chip_ids"],
            expected_chip_hashes=pre["chip_hashes"],
            expected_chip_base_hashes=pre.get("chip_base_hashes"),
            expected_chip_label_flags=pre.get("chip_label_flags"),
            expected_dom_token=pre.get("dom_token"),
            expected_url_path=expected_url_path,
        )
        if left.get("chips") or count_chips(page):
            raise CdpError(f"输入框里有清不掉的遗留附件（{left.get('chips') or count_chips(page)} 个），"
                           "拒绝在脏页面上提交——否则会把别人的上下文一起发出去")

    got = _paste(
        page,
        text,
        clear=(not require_clean),
        root_only=bool(require_clean),
        require_settled=True,
        expected_text_sha256=(None if require_clean else _EMPTY_SHA256),
        require_empty_before=True,
        expected_url_path=expected_url_path,
    )
    want = len(text)
    want_js = len(text.encode("utf-16-le")) // 2
    added = got["chips_after"] - got["chips_before"]

    def _finalize_injected(mode, min_len):
        _require_url_path(page, expected_url_path, "注入后核验")
        post_inj, post_text = _inspect_draft_state_with_text(page)
        want_chips = 0 if mode == "inline" else 1
        if post_inj.get("chips") != want_chips:
            raise CdpError(f"正文注入后附件数量异常（当前 {post_inj.get('chips')} 个，期望 {want_chips} 个）")
        if post_inj.get("text_len", 0) < min_len:
            raise CdpError(f"正文注入后内联长度不足（当前 {post_inj.get('text_len')} 字，期望至少 {min_len} 字）")
        cids = post_inj.get("chip_ids") or []
        chashes = post_inj.get("chip_hashes") or []
        cbhashes = post_inj.get("chip_base_hashes") or []
        lflags = post_inj.get("chip_label_flags") or [False] * len(cids)
        if expected_job_id:
            if any(cid not in (None, expected_job_id) for cid in cids):
                raise CdpError(f"正文注入后出现非本作业的文本附件卡片：{cids}")
            if any(cid is None and has_lbl for cid, has_lbl in zip(cids, lflags)):
                raise CdpError(f"正文注入后文本附件卡片预览身份无法核验：{cids}")
        if mode == "inline":
            if not _content_matches_injected(post_text, text, expected_job_id=expected_job_id):
                raise CdpError("正文注入后内容与待发送正文不一致，疑似注入期间被篡改")
        elif tail:
            if not _content_matches_injected(post_text, tail.strip(), expected_job_id=expected_job_id):
                raise CdpError("文本附件注入后内联尾注内容不一致，疑似注入期间被篡改")
        elif post_text:
            raise CdpError("无尾注文本附件注入后输入框出现未预期正文，疑似注入期间被篡改")
        got["text_sha256"] = post_inj["text_sha256"]
        got["expected_chips"] = post_inj["chips"]
        got["chip_ids"] = cids
        got["chip_hashes"] = chashes
        got["chip_base_hashes"] = cbhashes
        got["chip_label_flags"] = lflags
        got["snapshot"] = post_inj
        got["expected_mode"] = ("attachment_tail" if (mode == "attachment" and got.get("tail_inline")) else mode)
        return got

    if abs(got["len"] - want_js) <= max(8, want_js * 0.002):
        if added or got["chips_after"]:
            raise CdpError(f"正文按内联进去了，但同时多出 {got['chips_after']} 个附件，形态不干净")
        got["mode"] = "inline"
        return _finalize_injected("inline", max(1, want - max(8, int(want * 0.002))))

    if added == 1 and got["chips_before"] == 0 and got["chips_after"] == 1 and got["len"] == 0:
        got["mode"] = "attachment"
        got["requested_chars"] = want      # 只是"投进去多少"，不等于"附件里验到多少"
        min_tail = 0
        if tail:
            min_tail = max(8, int(len(tail.strip()) * 0.5))
            t = _paste(page, tail, clear=False, root_only=bool(require_clean),
                       budget=8000, require_settled=True,
                       expected_url_path=expected_url_path)
            if t["len"] < min_tail:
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
            _wait(page, "(() => {" + _SEND_ENABLED_FN + f" const b = ({_SEND_BTN}); return _sendEnabled(b); }})()",
                  "文本附件上传就绪（发送按钮可用）", timeout=PAGE_TIMEOUT)
            if count_chips(page) != got["chips_after"]:
                raise CdpError(f"文本附件等待就绪期间数量变化（期望 {got['chips_after']}），已停止")
            got["send_enabled"] = True
        return _finalize_injected("attachment", min_tail)

    raise CdpError(f"正文注入形态不对：落入 {got['len']} 字 / 期望 {want} 字，"
                   f"附件数 {got['chips_before']} → {got['chips_after']}"
                   f"（内联和附件两条路都没走通）")


class SendNotTaken(CdpError):
    """尚未点击，或点击后确证未发送；页面就绪后可重试。"""


def send(page, confirm=12, expected_uploads=None, expected_mode=None, expected_chips=None,
         expected_text_sha256=None, expected_job_id=None,
         expected_chip_ids=None, expected_chip_hashes=None,
         expected_chip_base_hashes=None, expected_chip_label_flags=None,
         expected_url_path=None, expected_prompt=None):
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
    _SENT_JS = "(() => {" + _MESSAGES_JS + _TEXT_JS + _SYNC_SHA256_JS + _CHIPS_JS + _CHIP_LABELS_FN + _UPLOADS_JS + _SEND_ENABLED_FN + """
        const el = """ + _COMPOSER + """;
        const send = """ + _SEND_BTN + """;
        const lt = _logical().trim();
        return JSON.stringify({
            len: el ? el.innerText.trim().length : -1,
            logical_len: lt.length,
            text: lt,
            chips: chips(),
            chip_labels: _chipLabels(),
            chip_label_flags: _chipLabelFlags(),
            chip_hashes: _chipHashes(),
            chip_base_hashes: _chipBaseHashes(),
            uploads: _upBtns().length,
            users: _messages('user').length,
            url: location.pathname,
            stop: !!(""" + _STOP_BTN + """),
            send: !!send,
            enabled: _sendEnabled(send)});
    })()"""

    def _chips_identity_ok(cids, chashes, lflags=None, cbhashes=None):
        flags = lflags if lflags is not None else [False] * len(cids)
        upgraded = _is_unlabelled_to_job_upgrade(
            len(cids), cids, expected_chips, expected_chip_ids,
            expected_chip_label_flags, expected_job_id,
            cur_base_hashes=cbhashes, exp_base_hashes=expected_chip_base_hashes,
        )
        if expected_job_id:
            if any(cid not in (None, expected_job_id) for cid in cids):
                return False
            if any(cid is None and has_lbl for cid, has_lbl in zip(cids, flags)):
                return False
        if expected_chip_ids is not None and expected_chip_ids != cids:
            if not upgraded:
                return False
        if expected_chip_hashes is not None and expected_chip_hashes != chashes:
            if not upgraded:
                return False
        return True

    def _read_base():
        guard_host(page)
        b = json.loads(page.evaluate(_SENT_JS, timeout=20))
        if expected_url_path is not None:
            want_p = _norm_url_path(expected_url_path)
            got_p = _norm_url_path(b.get("url"))
            if got_p != want_p:
                raise PreSendWrongPage(f"发送前页面路径为 {got_p}，与预期 {want_p} 不一致；未点击发送")
        b_text = b.pop("text", "")
        raw = b.pop("chip_labels", []) or []
        b["sha"] = hashlib.sha256(b_text.encode("utf-8")).hexdigest()
        b["chip_ids"] = _parse_chip_ids(raw)
        b["chip_hashes"] = b.get("chip_hashes") or []
        b["chip_base_hashes"] = b.get("chip_base_hashes") or []
        b["chip_label_flags"] = b.get("chip_label_flags") or [bool(c) for c in raw]
        return b

    def _has_payload(st):
        return st["len"] > 0 or st["chips"] > 0 or st["uploads"] > 0

    def _check_expected_mode(got_len, got_chips, exc_cls, min_len=1, exp_chips=None):
        want_chips = exp_chips if exp_chips is not None else expected_chips
        if expected_mode == "inline" and (got_chips > 0 or got_len < min_len):
            raise exc_cls(
                f"发送前正文形态或内容变化（当前正文 {got_len} 字，卡片 {got_chips} 个），"
                "缺少内联输出格式指令"
            )
        if expected_mode == "attachment_tail":
            chip_bad = (got_chips != want_chips) if want_chips is not None else (got_chips <= 0)
            if chip_bad or got_len < min_len:
                raise exc_cls(
                    f"发送前附件卡片或内联尾注变化（当前正文 {got_len} 字，卡片 {got_chips} 个）"
                )
        if expected_mode == "attachment":
            chip_bad = (got_chips != want_chips) if want_chips is not None else (got_chips <= 0)
            if chip_bad:
                raise exc_cls(f"发送前文本卡片数量变化（当前 {got_chips} 个）")

    # 判据一律跟点击前的基线比，不能用绝对值：续聊时 URL 本来就是 /c/...、
    # 本来就有用户消息，用绝对判据的话点击之前就"已发送"，校验形同虚设。
    try:
        guard_host(page)
        if expected_url_path is not None:
            cur_path = urlsplit(page.url()).path.rstrip("/") or "/"
            want_path = expected_url_path.rstrip("/") or "/"
            if cur_path != want_path:
                raise PreSendWrongPage(f"发送前页面路径为 {cur_path}，与预期 {want_path} 不一致；未点击发送")
        base = _read_base()
        # 附件卡片已出现后，发送按钮仍可能短暂禁用；首次点击前等它就绪，避免重传循环。
        deadline = time.monotonic() + PAGE_TIMEOUT
        while (base["send"] and not base["enabled"] and not base["stop"]
               and _has_payload(base) and time.monotonic() < deadline):
            time.sleep(0.25)
            guard_host(page)
            base = _read_base()
    except WrongPage as e:
        raise PreSendWrongPage(str(e)) from e
    except (CdpError, OSError) as e:
        raise SendNotTaken(f"发送前读取页面状态失败；未点击发送：{e}") from e
    if base["stop"] or not base["enabled"] or not _has_payload(base):
        raise SendNotTaken("发送前仍在生成或找不到发送控件；未点击发送")
    if expected_text_sha256 is not None and base["sha"] != expected_text_sha256:
        raise SendNotTaken("发送前正文哈希与注入结果不一致；未点击发送")
    if not _chips_identity_ok(base["chip_ids"], base["chip_hashes"], base.get("chip_label_flags"), base.get("chip_base_hashes")):
        raise SendNotTaken(f"发送前发现文本卡片身份不一致 {base['chip_ids']}；未点击发送")
    _check_expected_mode(base["logical_len"], base["chips"], SendNotTaken)

    def _verify_names(got, exc_cls=SendNotTaken):
        if expected_uploads is None:
            return
        missing, extra = _match_upload_names(expected_uploads, got)
        if missing or extra:
            raise exc_cls(
                f"发送前附件复验失败：上传件对不上：缺 {missing}，多余 {extra}（页面上是 {got}）"
            )

    def _url_transition_ok(st):
        if base["url"] != "/":
            raise CdpError(f"发送确认期间对话路径从 {base['url']} 跳转为 {st['url']}，疑似离开目标对话，按未知发送状态处理")
        if not st["url"].startswith("/c/"):
            raise CdpError(f"发送确认期间页面跳转到非对话路径 {st['url']}，按未知发送状态处理")
        if st["users"] > 1:
            raise CdpError(f"发送确认期间页面跳转到已有对话 {st['url']}（users={st['users']}），按未知发送状态处理")
        if st["users"] == 1:
            u_norm = st.get("last_user_norm") or ""
            u_text = st.get("last_user_text") or u_norm
            if expected_job_id:
                uids = st.get("user_job_ids")
                if (st.get("has_user_bubble") or u_norm) and expected_job_id not in (uids or []):
                    raise CdpError(f"发送确认期间跳转对话首条消息不含本作业 {expected_job_id}，按未知发送状态处理")
            elif expected_prompt and (st.get("has_user_bubble") or u_norm):
                if not _content_matches_injected(u_text, expected_prompt):
                    raise CdpError("发送确认期间跳转对话首条消息与本轮提示词不一致，按未知发送状态处理")
            elif snap_norm_prefix and (st.get("has_user_bubble") or u_norm):
                pfx = snap_norm_prefix[:min(24, len(snap_norm_prefix))]
                if pfx and not u_norm.startswith(pfx):
                    raise CdpError("发送确认期间跳转对话首条消息与本轮提示词不一致，按未知发送状态处理")
            return True
        return False

    def _is_inflight_transition(st):
        return (not st.get("guard_violation")
                and _norm_url_path(base["url"]) == "/"
                and (st.get("url") or "").startswith("/c/")
                and st.get("users", 0) == 0
                and (st.get("len", -1) <= 0 or st.get("stop") or (st.get("url") or "").startswith("/c/WEB:")))

    def _sent(st):
        # 任意一条成立就说明这一发已经出去了，绝不能再点。
        # 前几条是持久信号（发出去之后一直成立），后两条是瞬时的，
        # 极速档三秒就生成完、stop 会变回 send，所以不能只靠它们。
        if st.get("guard_violation"):
            raise CdpError(f"发送点击期间页面或草稿发生篡改（{st['guard_violation']}），按未知发送状态处理")
        if st["url"] != base["url"]:
            return _url_transition_ok(st)
        return ((base["len"] > 0 and st["len"] == 0)
                or (base["chips"] > 0 and st["chips"] < base["chips"])
                or (base["uploads"] > 0 and st["uploads"] < base["uploads"])
                or st["users"] > base["users"]
                or (st["stop"] and not base["stop"]))
    # 先等按钮可命中，再在同一次 JS 原子快照里同时读取可见性、按钮坐标与当前上传件名/形态/归属，
    # 消除 hit_point 与 verify 之间的窗口；此时尚未派发任何点击，非白名单异常属 SendNotTaken。
    try:
        page.wait_hittable(_SEND_BTN, "发送按钮")
        guard_host(page)
        snap = page.evaluate("(() => {" + _TEXT_JS + _SYNC_SHA256_JS + _CHIPS_JS + _CHIP_LABELS_FN + _UPLOADS_JS + _SEND_ENABLED_FN + """
            const vis = document.visibilityState;
            const el = (""" + _SEND_BTN + """);
            const enabled = _sendEnabled(el);
            let box = null;
            if (el && enabled) {
                const r = el.getBoundingClientRect();
                if (r.width && r.height) {
                    const x = r.left + r.width / 2, y = r.top + r.height / 2;
                    const top = (x >= 0 && y >= 0 && x < innerWidth && y < innerHeight)
                        ? document.elementFromPoint(x, y) : null;
                    if (top && (top === el || el.contains(top))) box = {x, y};
                }
            }
            return {vis, box, enabled, url: location.pathname,
                    uploads: _upNames(), chips: chips(),
                    chip_labels: _chipLabels(),
                    chip_label_flags: _chipLabelFlags(),
                    chip_hashes: _chipHashes(),
                    chip_base_hashes: _chipBaseHashes(),
                    len: _logical().trim().length, text: _logical().trim()};
        })()""", timeout=20)
    except WrongPage as e:
        raise PreSendWrongPage(str(e)) from e
    except (CdpError, OSError) as e:
        raise SendNotTaken(f"发送前检查按钮与附件失败；未点击发送：{e}") from e
    if expected_url_path is not None and _norm_url_path(snap.get("url")) != _norm_url_path(expected_url_path):
        raise PreSendWrongPage(f"发送前快照页面路径为 {snap.get('url')}，与预期 {expected_url_path} 不一致；未点击发送")
    snap_text = snap.pop("text", "")
    snap_norm_prefix = _normalize_injected_text(snap_text)[:48]
    snap_sha = hashlib.sha256(snap_text.encode("utf-8")).hexdigest()
    snap_raw_labels = snap.pop("chip_labels", []) or []
    snap_chip_ids = _parse_chip_ids(snap_raw_labels)
    snap_chip_hashes = snap.get("chip_hashes") or []
    snap_chip_base_hashes = snap.get("chip_base_hashes") or []
    snap_chip_flags = snap.get("chip_label_flags") or [bool(c) for c in snap_raw_labels]
    if not snap.get("enabled"):
        raise SendNotTaken("发送按钮在点击前变为不可用；未点击发送")
    if expected_text_sha256 is not None and snap_sha != expected_text_sha256:
        raise SendNotTaken("发送前快照正文与注入结果不一致；未点击发送")
    if not _chips_identity_ok(snap_chip_ids, snap_chip_hashes, snap_chip_flags, snap_chip_base_hashes):
        raise SendNotTaken(f"发送前快照发现文本卡片身份不一致 {snap_chip_ids}；未点击发送")
    exp_snap_chips = expected_chips if expected_chips is not None else base["chips"]
    _check_expected_mode(snap.get("len", 0), snap.get("chips", 0), SendNotTaken,
                         min_len=1, exp_chips=exp_snap_chips)
    snap_logical_len = snap.get("len", 0)
    snap_uploads = list(snap.get("uploads") or [])
    _verify_names(snap_uploads, SendNotTaken)

    _PRECLICK_CHECK_FN = _SYNC_SHA256_JS + _MESSAGES_JS + _TEXT_JS + _CHIPS_JS + _CHIP_LABELS_FN + _UPLOADS_JS + _SEND_ENABLED_FN + """
        const _arrEq = (a, b) => Array.isArray(b) && a.length === b.length && a.every((v, i) => v === b[i]);
        const _payloadOk = () => {
            if (_sha256Hex(_logical().trim()) !== ARG.sha) return false;
            if (chips() !== ARG.chips) return false;
            if (!_arrEq(_chipHashes(), ARG.chip_hashes)) return false;
            if (!_arrEq(_upNames(), ARG.uploads)) return false;
            return true;
        };
        const _compSelector = '#prompt-textarea, [contenteditable="true"], textarea';
        const _nodeHasNonEmptyComp = n => {
            if (!n || n.nodeType !== 1) return false;
            const c = (n.matches && n.matches(_compSelector)) ? n : (n.querySelector && n.querySelector(_compSelector));
            return !!(c && (c.textContent || '').replace(/[\\s\\u200b\\ufeff]+/g, '').length > 0);
        };
        const _recParentCompMut = rc => {
            if (!rc) return false;
            const comp0 = window.__cghComp0;
            if (comp0 && comp0.contains && rc.target !== comp0 && comp0.contains(rc.target)) return false;
            if ([...(rc.addedNodes || [])].some(_nodeHasNonEmptyComp)) return true;
            const t = rc.target;
            const compEl = t && t.nodeType === 1
                ? (t.closest ? t.closest(_compSelector) : null)
                : (t && t.parentElement && t.parentElement.closest ? t.parentElement.closest(_compSelector) : null);
            if (compEl && compEl !== comp0 && _recNonEmptyAddedOrData(rc)) return true;
            return false;
        };
        const _normPath = p => ((p || '/').replace(/\\/+$/, '') || '/');
        const _checkSendContext = (b) => {
            if (ARG.hosts && !ARG.hosts.includes(location.host)) return 'wrong_host';
            if (_normPath(location.pathname) !== _normPath(ARG.url)) return 'path_changed';
            if (_messages('user').length !== ARG.users) return 'users_changed';
            if (""" + _STOP_BTN + """) return 'generating';
            if (window.__cghComp0 && ((""" + _COMPOSER + """) !== window.__cghComp0 || !window.__cghComp0.isConnected)) {
                return 'composer_replaced';
            }
            if (!b || !b.isConnected || (""" + _SEND_BTN + """) !== b || !_sendEnabled(b)) return 'not_ready';
            if (ARG.x !== undefined && ARG.x !== null && ARG.y !== undefined && ARG.y !== null
                && typeof document.elementFromPoint === 'function') {
                const top = document.elementFromPoint(ARG.x, ARG.y);
                if (!top || !(top === b || b.contains(top))) return 'occluded';
            }
            if (!_payloadOk()) return 'draft_changed';
            return 'ok';
        };
        const _recNonEmptyAddedOrData = rc => {
            if (!rc) return false;
            if (rc.type === 'characterData') {
                return !!((rc.target && rc.target.data) || '').replace(/[\\s\\u200b\\ufeff]+/g, '').length;
            }
            return [...(rc.addedNodes || [])].some(n => (
                ((n.textContent || n.data || '').replace(/[\\s\\u200b\\ufeff]+/g, '').length > 0)
                || (n.nodeType === 1 && n.hasAttribute && n.hasAttribute('data-inline-selection-pill'))
            ));
        };
        const _flushComposerMut = () => {
            const obs = window.__cghComposerObs;
            if (obs) {
                try {
                    const recs = obs.takeRecords();
                    if (recs && recs.some(_recNonEmptyAddedOrData)) window.__cghComposerMutated = true;
                } catch (_) {}
            }
            const pObs = window.__cghCompParentObs;
            if (pObs) {
                try {
                    const precs = pObs.takeRecords();
                    if (precs && precs.some(_recParentCompMut)) window.__cghComposerMutated = true;
                } catch (_) {}
            }
            return !!window.__cghComposerMutated;
        };
        const _cleanupSendGuard = () => {
            if (window.__cghSendGuardCleanup) {
                try { window.__cghSendGuardCleanup(); } catch (_) {}
            }
        };
        const _installSendGuard = (b0) => {
            _cleanupSendGuard();
            let compObs = null, parentObs = null;
            const capNodes = [], clickBubbleNodes = [], attachedSubmitCap = new Set(), attachedSubmitBub = new Set();
            const domTrapRestores = [], propRestores = [], protoOwners = [], duringGuardAdds = [];
            let onMove = null, onClick = null, onClickBubble = null, checkSubmit = null, checkSubmitBubble = null;
            window.__cghSendGuardCleanup = () => {
                for (let i = domTrapRestores.length - 1; i >= 0; i--) {
                    const item = domTrapRestores[i];
                    try {
                        if (item.desc) Object.defineProperty(item.owner, item.prop, item.desc);
                        else item.owner[item.prop] = item.method;
                    } catch (_) {}
                }
                for (let i = propRestores.length - 1; i >= 0; i--) {
                    const pr = propRestores[i];
                    try {
                        const finalFn = pr.getRaw();
                        if (pr.ownBefore) Object.defineProperty(pr.target, pr.propName, pr.ownBefore);
                        else delete pr.target[pr.propName];
                        if (pr.protoSet) pr.protoSet.call(pr.target, finalFn);
                        else if (finalFn) pr.target[pr.propName] = finalFn;
                    } catch (_) {}
                }
                for (const po of protoOwners) {
                    po.obj.addEventListener = po.origAdd;
                    if (po.origRem) po.obj.removeEventListener = po.origRem;
                }
                for (const reg of duringGuardAdds) {
                    if (reg.removed) continue;
                    try {
                        reg.target.removeEventListener(reg.type, reg.wrapped, reg.opts);
                        reg.target.addEventListener(reg.type, reg.listener, reg.opts);
                    } catch (_) {}
                }
                if (onMove) {
                    window.removeEventListener('pointerup', onMove, {capture: true});
                    window.removeEventListener('mouseup', onMove, {capture: true});
                }
                if (onClick) for (const n of capNodes) n.removeEventListener('click', onClick, {capture: true});
                if (onClickBubble) for (const n of clickBubbleNodes) n.removeEventListener('click', onClickBubble, {capture: false});
                if (checkSubmit) for (const sn of attachedSubmitCap) sn.removeEventListener('submit', checkSubmit, {capture: true});
                if (checkSubmitBubble) for (const sn of attachedSubmitBub) sn.removeEventListener('submit', checkSubmitBubble, {capture: false});
                if (compObs) compObs.disconnect();
                if (parentObs) parentObs.disconnect();
                window.__cghComposerObs = null;
                window.__cghCompParentObs = null;
                window.__cghComp0 = null;
                window.__cghSendGuardCleanup = null;
            };
            try {
            window.__cghSendViolation = null;
            window.__cghComposerMutated = false;
            const comp0 = """ + _COMPOSER + """;
            window.__cghComp0 = comp0 || null;
            const gForm = (comp0 && comp0.closest && comp0.closest('form')) || (b0 && b0.closest && b0.closest('form')) || (comp0 && comp0.parentElement) || document.body;
            compObs = (comp0 && typeof MutationObserver === 'function')
                ? new MutationObserver(recs => {
                    if (recs && recs.some(_recNonEmptyAddedOrData)) window.__cghComposerMutated = true;
                })
                : null;
            parentObs = (gForm && typeof MutationObserver === 'function')
                ? new MutationObserver(recs => {
                    if (recs && recs.some(_recParentCompMut)) window.__cghComposerMutated = true;
                })
                : null;
            if (compObs && comp0) {
                compObs.observe(comp0, {childList: true, subtree: true, characterData: true});
                window.__cghComposerObs = compObs;
            }
            if (parentObs && gForm) {
                parentObs.observe(gForm, {childList: true, subtree: true, characterData: true});
                window.__cghCompParentObs = parentObs;
            }
            const _ancestorsOf = (el, acc) => {
                let cur = el;
                while (cur) { acc.add(cur); cur = cur.parentElement; }
            };
            const _capSet = new Set([window, document]);
            _ancestorsOf(b0, _capSet);
            _ancestorsOf(gForm, _capSet);
            _ancestorsOf(comp0, _capSet);
            if (b0 && b0.form) _ancestorsOf(b0.form, _capSet);
            capNodes.push(..._capSet);
            const submitNodes = [..._capSet];
            const submitBubbleNodes = [..._capSet];
            clickBubbleNodes.push(..._capSet);
            for (const s of submitNodes) attachedSubmitCap.add(s);
            for (const s of submitBubbleNodes) attachedSubmitBub.add(s);
            const _blockEv = (ev) => {
                if (ev && typeof ev.stopImmediatePropagation === 'function') {
                    ev.stopImmediatePropagation();
                    ev.preventDefault();
                }
            };
            const _isCleanSpaNav = () => {
                const lt = _logical().trim();
                const hasNonEmptyDraft = !!(lt || chips() > 0 || _upNames().length > 0);
                const alreadySent = !lt && (!!(""" + _STOP_BTN + """) || _messages('user').length > ARG.users);
                return (_normPath(ARG.url) === '/'
                    && _normPath(location.pathname).startsWith('/c/')
                    && !hasNonEmptyDraft
                    && !_flushComposerMut()
                    && alreadySent);
            };
            const _isCleanSentNow = () => {
                if (window.__cghSendViolation || _flushComposerMut()) return false;
                if (ARG.hosts && !ARG.hosts.includes(location.host)) return false;
                const pathOk = _normPath(location.pathname) === _normPath(ARG.url) || _isCleanSpaNav();
                if (!pathOk) return false;
                const lt = _logical().trim();
                const hasNonEmptyDraft = !!(lt || chips() > 0 || _upNames().length > 0);
                return !hasNonEmptyDraft && (!!(""" + _STOP_BTN + """) || _messages('user').length > ARG.users);
            };
            const check = (blockClick, ev) => {
                if (window.__cghSendViolation) {
                    if (blockClick) _blockEv(ev);
                    return;
                }
                if (_isCleanSentNow()) return;
                if (b0 && ev && ev.target && !(ev.target === b0 || (b0.contains && b0.contains(ev.target)))) {
                    window.__cghSendViolation = (ev.type || 'ev') + ':wrong_target';
                    if (blockClick) _blockEv(ev);
                    return;
                }
                if (_flushComposerMut()) {
                    window.__cghSendViolation = (ev ? ev.type : 'mut') + ':composer_mutated';
                    if (blockClick) _blockEv(ev);
                    return;
                }
                const why = _checkSendContext(b0 || (""" + _SEND_BTN + """));
                if (why !== 'ok') {
                    window.__cghSendViolation = ev.type + ':' + why;
                    if (blockClick) _blockEv(ev);
                }
            };
            const _captureTamperWhy = (prefix, ev) => {
                if (window.__cghSendViolation) return window.__cghSendViolation;
                if (_isCleanSentNow()) return null;
                if (prefix === 'submit' && gForm && ev && ev.target && ev.target !== gForm) return 'submit:wrong_target';
                if (prefix === 'click' && b0 && ev && ev.target && !(ev.target === b0 || (b0.contains && b0.contains(ev.target)))) {
                    return 'click:wrong_target';
                }
                if (_flushComposerMut()) return prefix + ':composer_mutated';
                if (ARG.hosts && !ARG.hosts.includes(location.host)) return prefix + ':wrong_host';
                const pathChanged = _normPath(location.pathname) !== _normPath(ARG.url);
                if (pathChanged && !_isCleanSpaNav()) return prefix + ':path_changed';
                const lt = _logical().trim();
                const hasNonEmptyDraft = !!(lt || chips() > 0 || _upNames().length > 0);
                const alreadySent = !lt && (!!(""" + _STOP_BTN + """) || _messages('user').length > ARG.users);
                if (comp0 && ((""" + _COMPOSER + """) !== comp0 || !comp0.isConnected)) {
                    if (hasNonEmptyDraft || !alreadySent) return prefix + ':composer_replaced';
                }
                if (!alreadySent && !_payloadOk()) return prefix + ':draft_changed';
                return null;
            };
            const checkSubmitFn = (ev) => {
                if (window.__cghSendViolation) {
                    _blockEv(ev);
                    return;
                }
                const why = _captureTamperWhy('submit', ev);
                if (why) {
                    window.__cghSendViolation = why;
                    _blockEv(ev);
                }
            };
            checkSubmit = checkSubmitFn;
            const _checkTamperedAfterDispatch = (prefix, ev, expectFormTarget) => {
                if (window.__cghSendViolation) {
                    _blockEv(ev);
                    return true;
                }
                if (expectFormTarget && gForm && ev && ev.target && ev.target !== gForm) {
                    window.__cghSendViolation = prefix + ':wrong_target';
                    _blockEv(ev);
                    return true;
                }
                if (_flushComposerMut()) {
                    window.__cghSendViolation = prefix + ':composer_mutated';
                    _blockEv(ev);
                    return true;
                }
                if (ARG.hosts && !ARG.hosts.includes(location.host)) {
                    window.__cghSendViolation = prefix + ':wrong_host';
                    _blockEv(ev);
                    return true;
                }
                const pathChanged = _normPath(location.pathname) !== _normPath(ARG.url);
                if (pathChanged && !_isCleanSpaNav()) {
                    window.__cghSendViolation = prefix + ':path_changed';
                    _blockEv(ev);
                    return true;
                }
                const lt = _logical().trim();
                const hasNonEmptyDraft = !!(lt || chips() > 0 || _upNames().length > 0);
                const alreadySent = !lt && (!!(""" + _STOP_BTN + """) || _messages('user').length > ARG.users);
                if (hasNonEmptyDraft && comp0 && ((""" + _COMPOSER + """) !== comp0 || !comp0.isConnected)) {
                    window.__cghSendViolation = prefix + ':composer_replaced';
                    _blockEv(ev);
                    return true;
                }
                if (hasNonEmptyDraft && !alreadySent && !_payloadOk()) {
                    window.__cghSendViolation = prefix + ':draft_changed';
                    _blockEv(ev);
                    return true;
                }
                return false;
            };
            const checkSubmitBubbleFn = (ev) => {
                _checkTamperedAfterDispatch('submit', ev, true);
            };
            checkSubmitBubble = checkSubmitBubbleFn;
            const _rearmSubmit = () => {
                const curForms = new Set([
                    comp0 && comp0.closest && comp0.closest('form'),
                    b0 && b0.form,
                    b0 && b0.closest && b0.closest('form'),
                ].filter(Boolean));
                for (const f of curForms) {
                    if (!attachedSubmitCap.has(f)) {
                        f.addEventListener('submit', checkSubmit, {capture: true});
                        attachedSubmitCap.add(f);
                    }
                    if (!attachedSubmitBub.has(f)) {
                        f.addEventListener('submit', checkSubmitBubble, {capture: false});
                        attachedSubmitBub.add(f);
                    }
                    const fp = f.parentElement;
                    if (fp && !attachedSubmitCap.has(fp)) {
                        fp.addEventListener('submit', checkSubmit, {capture: true});
                        attachedSubmitCap.add(fp);
                    }
                    if (fp && !attachedSubmitBub.has(fp)) {
                        fp.addEventListener('submit', checkSubmitBubble, {capture: false});
                        attachedSubmitBub.add(fp);
                    }
                }
            };
            const onMoveFn = ev => check(false, ev);
            const onClickFn = ev => check(true, ev);
            const onClickBubbleFn = ev => {
                if (_isCleanSentNow()) return;
                if (b0 && ev && ev.target && !(ev.target === b0 || (b0.contains && b0.contains(ev.target)))) {
                    window.__cghSendViolation = 'click:wrong_target';
                    _blockEv(ev);
                    return;
                }
                if (_checkTamperedAfterDispatch('click', ev, false)) return;
                _rearmSubmit();
            };
            onMove = onMoveFn;
            onClick = onClickFn;
            onClickBubble = onClickBubbleFn;
            const wrappedFns = new WeakSet([onMove, onClick, onClickBubble, checkSubmit, checkSubmitBubble]);
            const guardedEvTypes = new Set(['click', 'submit', 'pointerup', 'mouseup']);
            const listenerWrappers = new WeakMap();
            const candObjs = [];
            if (typeof EventTarget !== 'undefined' && EventTarget.prototype) candObjs.push(EventTarget.prototype);
            if (typeof Element !== 'undefined' && Element.prototype) candObjs.push(Element.prototype);
            if (window) candObjs.push(window);
            if (document) candObjs.push(document);
            for (const targetObj of candObjs) {
                let cur = targetObj;
                while (cur && cur !== Object.prototype) {
                    if (Object.prototype.hasOwnProperty.call(cur, 'addEventListener')
                        && !protoOwners.some(p => p.obj === cur)) {
                        const origAdd = cur.addEventListener;
                        const origRem = Object.prototype.hasOwnProperty.call(cur, 'removeEventListener') ? cur.removeEventListener : null;
                        protoOwners.push({obj: cur, origAdd, origRem});
                    }
                    cur = Object.getPrototypeOf(cur);
                }
            }
            window.addEventListener('pointerup', onMove, {capture: true});
            window.addEventListener('mouseup', onMove, {capture: true});
            for (const n of capNodes) n.addEventListener('click', onClick, {capture: true});
            for (const n of clickBubbleNodes) n.addEventListener('click', onClickBubble, {capture: false});
            for (const sn of submitNodes) sn.addEventListener('submit', checkSubmit, {capture: true});
            for (const sn of submitBubbleNodes) sn.addEventListener('submit', checkSubmitBubble, {capture: false});

            const _inTrackedComp = n => !!(comp0 && n && (n === comp0 || (comp0.contains && comp0.contains(n))));
            const _stripEmpty = s => String(s || '').replace(/[\\s\\u200b\\ufeff]+/g, '');
            const _nodeHasTamperText = n => {
                if (!n) return false;
                if (typeof n === 'string') return _stripEmpty(n).length > 0;
                if (n.nodeType === 3) return _stripEmpty(n.data).length > 0;
                if (n.nodeType !== 1) return false;
                if (n.hasAttribute && n.hasAttribute('data-inline-selection-pill')) return true;
                return _stripEmpty(n.textContent).length > 0;
            };
            const _formInsertIsTamperComp = (target, nodes) => {
                if (!gForm || !target || !(target === gForm || (gForm.contains && gForm.contains(target)))) return false;
                for (const nn of nodes) {
                    if (!nn || nn.nodeType !== 1) continue;
                    const c = (nn.matches && nn.matches(_compSelector)) ? nn : (nn.querySelector && nn.querySelector(_compSelector));
                    if (c && _stripEmpty(c.textContent).length > 0) return true;
                }
                return false;
            };
            const _findPropDesc = (proto, prop) => {
                let c = proto;
                while (c && c !== Object.prototype) {
                    const d = Object.getOwnPropertyDescriptor(c, prop);
                    if (d) return {owner: c, desc: d};
                    c = Object.getPrototypeOf(c);
                }
                return null;
            };
            const _hookAccessor = (proto, prop, checkWrite) => {
                if (!proto) return;
                const found = _findPropDesc(proto, prop);
                if (!found || !found.desc.configurable || typeof found.desc.set !== 'function') return;
                const {owner, desc} = found;
                if (domTrapRestores.some(r => r.owner === owner && r.prop === prop)) return;
                domTrapRestores.push({owner, prop, desc});
                Object.defineProperty(owner, prop, {
                    configurable: true,
                    enumerable: desc.enumerable,
                    get: desc.get,
                    set(v) {
                        if (checkWrite(this, v)) return;
                        return desc.set.call(this, v);
                    },
                });
            };
            const _hookMethod = (proto, name, makeWrap) => {
                if (!proto || !Object.prototype.hasOwnProperty.call(proto, name)) return;
                const orig = proto[name];
                if (typeof orig !== 'function') return;
                if (domTrapRestores.some(r => r.owner === proto && r.prop === name)) return;
                domTrapRestores.push({owner: proto, prop: name, method: orig});
                proto[name] = makeWrap(orig);
            };
            const _textProto = typeof CharacterData !== 'undefined' ? CharacterData.prototype : (typeof Text !== 'undefined' ? Text.prototype : null);
            const _nodeProto = (typeof Node !== 'undefined' && Node.prototype) ? Node.prototype : (comp0 ? Object.getPrototypeOf(Object.getPrototypeOf(comp0)) : null);
            const _elProto = typeof Element !== 'undefined' ? Element.prototype : null;
            const _htmlElProto = typeof HTMLElement !== 'undefined' ? HTMLElement.prototype : null;
            const _domTrapFlag = () => { if (!window.__cghSendViolation) window.__cghSendViolation = 'dom:composer_mutated'; };
            _hookAccessor(_nodeProto, 'textContent', (self, v) => {
                if (_inTrackedComp(self) && _stripEmpty(v).length > 0) { _domTrapFlag(); return true; }
                return false;
            });
            _hookAccessor(_nodeProto, 'nodeValue', (self, v) => {
                if (_inTrackedComp(self) && _stripEmpty(v).length > 0) { _domTrapFlag(); return true; }
                return false;
            });
            _hookAccessor(_htmlElProto || _elProto, 'innerText', (self, v) => {
                if (_inTrackedComp(self) && _stripEmpty(v).length > 0) { _domTrapFlag(); return true; }
                return false;
            });
            _hookAccessor(_elProto, 'innerHTML', (self, v) => {
                const raw = String(v || '');
                const vis = raw.replace(/<[^>]*>/g, '');
                if (_inTrackedComp(self) && (_stripEmpty(vis).length > 0 || raw.includes('data-inline-selection-pill'))) {
                    _domTrapFlag();
                    return true;
                }
                return false;
            });
            _hookAccessor(_textProto, 'data', (self, v) => {
                if (_inTrackedComp(self) && _stripEmpty(v).length > 0) { _domTrapFlag(); return true; }
                return false;
            });
            if (_textProto) {
                _hookMethod(_textProto, 'appendData', orig => function(arg) {
                    if (_inTrackedComp(this) && _stripEmpty(arg).length > 0) { _domTrapFlag(); return; }
                    return orig.call(this, arg);
                });
                _hookMethod(_textProto, 'insertData', orig => function(off, arg) {
                    if (_inTrackedComp(this) && _stripEmpty(arg).length > 0) { _domTrapFlag(); return; }
                    return orig.call(this, off, arg);
                });
                _hookMethod(_textProto, 'replaceData', orig => function(off, cnt, arg) {
                    if (_inTrackedComp(this)) {
                        const old = String(this.data || '');
                        const next = old.slice(0, off) + String(arg || '') + old.slice(off + cnt);
                        if (_stripEmpty(next).length > 0) { _domTrapFlag(); return; }
                    }
                    return orig.call(this, off, cnt, arg);
                });
                _hookMethod(_textProto, 'deleteData', orig => function(off, cnt) {
                    if (_inTrackedComp(this)) {
                        const old = String(this.data || '');
                        const next = old.slice(0, off) + old.slice(off + cnt);
                        if (_stripEmpty(next).length > 0) { _domTrapFlag(); return; }
                    }
                    return orig.call(this, off, cnt);
                });
            }
            const _checkNodeInsert = (self, nodes) => {
                if (_inTrackedComp(self) && nodes.some(_nodeHasTamperText)) {
                    if (!window.__cghSendViolation) window.__cghSendViolation = 'dom:composer_mutated';
                    return true;
                }
                if (_formInsertIsTamperComp(self, nodes)) {
                    if (!window.__cghSendViolation) window.__cghSendViolation = 'dom:composer_replaced';
                    return true;
                }
                return false;
            };
            for (const p of [...new Set([_nodeProto, _elProto].filter(Boolean))]) {
                _hookMethod(p, 'appendChild', orig => function(c) {
                    if (_checkNodeInsert(this, [c])) return c;
                    return orig.call(this, c);
                });
                _hookMethod(p, 'insertBefore', orig => function(c, ref) {
                    if (_checkNodeInsert(this, [c])) return c;
                    return orig.call(this, c, ref);
                });
                _hookMethod(p, 'replaceChild', orig => function(nc, oc) {
                    if (_checkNodeInsert(this, [nc])) return oc;
                    return orig.call(this, nc, oc);
                });
                _hookMethod(p, 'append', orig => function(...args) {
                    if (_checkNodeInsert(this, args)) return;
                    return orig.apply(this, args);
                });
                _hookMethod(p, 'prepend', orig => function(...args) {
                    if (_checkNodeInsert(this, args)) return;
                    return orig.apply(this, args);
                });
                _hookMethod(p, 'replaceChildren', orig => function(...args) {
                    if (_checkNodeInsert(this, args)) return;
                    return orig.apply(this, args);
                });
            }

            const _wrapHandler = (evType, fn) => {
                if (typeof fn !== 'function' || wrappedFns.has(fn)) return fn;
                const wf = function(ev) {
                    if (window.__cghSendViolation) {
                        _blockEv(ev);
                        return false;
                    }
                    try {
                        return fn.call(this, ev);
                    } finally {
                        if (!window.__cghSendViolation) {
                            _checkTamperedAfterDispatch(evType, ev, false);
                        } else {
                            _blockEv(ev);
                        }
                    }
                };
                wrappedFns.add(wf);
                return wf;
            };
            for (const pt of capNodes) {
                if (!pt || (pt.nodeType !== 1 && pt !== document)) continue;
                for (const [evType, propName] of [['click', 'onclick'], ['submit', 'onsubmit']]) {
                    const found = _findPropDesc(pt, propName);
                    if (found && !found.desc.configurable) continue;
                    const ownBefore = Object.getOwnPropertyDescriptor(pt, propName);
                    let rawFn = typeof pt[propName] === 'function' ? pt[propName] : null;
                    let wrappedFn = rawFn ? _wrapHandler(evType, rawFn) : null;
                    propRestores.push({target: pt, propName, ownBefore, getRaw: () => rawFn, protoSet: found && found.desc && found.desc.set});
                    if (wrappedFn && found && found.desc && typeof found.desc.set === 'function') {
                        found.desc.set.call(pt, wrappedFn);
                    }
                    Object.defineProperty(pt, propName, {
                        configurable: true,
                        get() { return rawFn; },
                        set(v) {
                            rawFn = typeof v === 'function' ? v : null;
                            wrappedFn = rawFn ? _wrapHandler(evType, rawFn) : null;
                            if (found && found.desc && typeof found.desc.set === 'function') {
                                found.desc.set.call(this, wrappedFn);
                            }
                        },
                    });
                }
            }

            for (const po of protoOwners) {
                const {obj, origAdd, origRem} = po;
                obj.addEventListener = function(type, listener, opts) {
                    if (typeof listener !== 'function' && (!listener || typeof listener.handleEvent !== 'function')) {
                        return origAdd.call(this, type, listener, opts);
                    }
                    if (!guardedEvTypes.has(type) || wrappedFns.has(listener)) {
                        return origAdd.call(this, type, listener, opts);
                    }
                    const isCap = typeof opts === 'boolean' ? opts : !!(opts && opts.capture);
                    const isOnce = !!(opts && typeof opts === 'object' && opts.once);
                    if (duringGuardAdds.some(r => !r.removed && r.target === this && r.type === type && r.listener === listener && r.isCap === isCap)) {
                        return;
                    }
                    const reg = {target: this, type, listener, wrapped: null, opts, isCap, isOnce, removed: false};
                    let wMap = listenerWrappers.get(listener);
                    if (!wMap) { wMap = {}; listenerWrappers.set(listener, wMap); }
                    const wk = type + ':' + (isCap ? '1' : '0');
                    if (!wMap[wk]) {
                        const wrapped = function(ev) {
                            if (reg.isOnce) reg.removed = true;
                            if (window.__cghSendViolation) {
                                _blockEv(ev);
                                return;
                            }
                            try {
                                return (typeof listener === 'function')
                                    ? listener.call(this, ev)
                                    : listener.handleEvent(ev);
                            } finally {
                                if (type === 'click' || type === 'submit') {
                                    if (window.__cghSendViolation) {
                                        _blockEv(ev);
                                    } else if (isCap) {
                                        const why = _captureTamperWhy(type, ev);
                                        if (why) {
                                            window.__cghSendViolation = why;
                                            _blockEv(ev);
                                        }
                                    } else {
                                        _checkTamperedAfterDispatch(type, ev, false);
                                    }
                                }
                            }
                        };
                        wrappedFns.add(wrapped);
                        wMap[wk] = wrapped;
                    }
                    reg.wrapped = wMap[wk];
                    duringGuardAdds.push(reg);
                    return origAdd.call(this, type, wMap[wk], opts);
                };
                if (origRem) {
                    obj.removeEventListener = function(type, listener, opts) {
                        const isCap = typeof opts === 'boolean' ? opts : !!(opts && opts.capture);
                        for (const reg of duringGuardAdds) {
                            if (!reg.removed && reg.target === this && reg.type === type && reg.listener === listener && reg.isCap === isCap) {
                                reg.removed = true;
                            }
                        }
                        const wMap = listener && listenerWrappers.get(listener);
                        const wrapped = wMap && wMap[type + ':' + (isCap ? '1' : '0')];
                        if (wrapped) origRem.call(this, type, wrapped, opts);
                        return origRem.call(this, type, listener, opts);
                    };
                }
            }
            } catch (err) {
                _cleanupSendGuard();
                throw err;
            }
        };
    """
    _check_args = {
        "hosts": sorted(CHATGPT_HOSTS),
        "url": (_norm_url_path(expected_url_path) if expected_url_path is not None else _norm_url_path(base["url"])),
        "users": base["users"],
        "sha": snap_sha,
        "chips": snap.get("chips", 0),
        "chip_hashes": snap_chip_hashes,
        "uploads": snap_uploads,
    }

    visible_guard_armed = False
    if snap.get("vis") == "hidden":
        click_res = page.call_fn(_PRECLICK_CHECK_FN + """
            const el = (""" + _SEND_BTN + """);
            const pre = _checkSendContext(el);
            if (pre !== 'ok') return pre;
            _installSendGuard(el);
            try {
                const r = el.getBoundingClientRect();
                const x = r.left + r.width / 2, y = r.top + r.height / 2;
                const o = {bubbles: true, cancelable: true, composed: true,
                           clientX: x, clientY: y, button: 0,
                           pointerId: 1, pointerType: 'mouse', isPrimary: true};
                const _hostOk = () => !(ARG.hosts && !ARG.hosts.includes(location.host));
                const P = (t, ex) => _hostOk() && (el.dispatchEvent(new PointerEvent(t, {...o, ...ex})), true);
                const M = (t, ex) => _hostOk() && (el.dispatchEvent(new MouseEvent(t, {...o, ...ex})), true);
                for (const fn of [
                    () => P('pointerover', {buttons: 0}), () => P('pointerenter', {bubbles: false, buttons: 0}),
                    () => P('pointermove', {buttons: 0}), () => M('mousemove', {buttons: 0}),
                ]) {
                    if (!fn()) return 'wrong_host';
                }
                let down = false;
                for (const fn of [
                    () => { if (!_hostOk()) return false; down = true; return P('pointerdown', {buttons: 1}); },
                    () => M('mousedown', {buttons: 1}),
                    () => P('pointerup', {buttons: 0}),
                    () => M('mouseup', {buttons: 0}),
                ]) {
                    if (!fn()) return down ? 'mid_wrong_host' : 'wrong_host';
                }
                if (window.__cghSendViolation) return 'mid_viol_' + window.__cghSendViolation;
                const mid = _checkSendContext(el);
                if (mid !== 'ok') return 'mid_' + mid;
                if (el.type === 'submit') {
                    if (!_hostOk()) return 'mid_wrong_host';
                    el.click();
                } else {
                    if (!M('click', {buttons: 0})) return 'mid_wrong_host';
                }
                if (window.__cghSendViolation) return 'mid_viol_' + window.__cghSendViolation;
                if (_flushComposerMut()) return 'mid_viol_click:composer_mutated';
                return 'clicked';
            } finally {
                _cleanupSendGuard();
            }
        """, _check_args, timeout=20)
        if click_res == "wrong_host":
            try:
                guard_host(page)
            except WrongPage as e:
                raise PreSendWrongPage(str(e)) from e
            raise PreSendWrongPage("后台点击前页面离开白名单域名")
        if click_res.startswith("mid_"):
            raise CdpError(f"后台点击派发期间页面或草稿状态发生变化（{click_res}），按未知发送状态处理")
        if click_res != "clicked":
            raise SendNotTaken(f"后台发送前草稿或按钮状态变化（{click_res}）；未点击发送")
    elif snap.get("box"):
        _vis_check_args = dict(_check_args, x=snap["box"]["x"], y=snap["box"]["y"])

        def _visible_preclick_guard():
            nonlocal visible_guard_armed
            try:
                guard_host(page)
            except WrongPage as e:
                raise PreSendWrongPage(str(e)) from e
            visible_guard_armed = True
            st_ok = page.call_fn(_PRECLICK_CHECK_FN + """
                const b = (""" + _SEND_BTN + """);
                const r = _checkSendContext(b);
                if (r !== 'ok') { _cleanupSendGuard(); return r; }
                _installSendGuard(b);
                return 'ok';
            """, _vis_check_args, timeout=15)
            if st_ok == "wrong_host":
                visible_guard_armed = False
                raise PreSendWrongPage("点击前页面离开白名单域名")
            if st_ok != "ok":
                visible_guard_armed = False
                raise SendNotTaken(f"可见页点击前草稿或按钮状态变化（{st_ok}）；未点击发送")

        def _visible_postpress_guard():
            nonlocal visible_guard_armed
            st_ok = page.call_fn(_PRECLICK_CHECK_FN + """
                if (window.__cghSendViolation) {
                    const v = 'viol_' + window.__cghSendViolation;
                    _cleanupSendGuard();
                    return v;
                }
                if (_flushComposerMut()) {
                    _cleanupSendGuard();
                    return 'viol_composer_mutated';
                }
                const r = _checkSendContext(""" + _SEND_BTN + """);
                if (r !== 'ok') _cleanupSendGuard();
                return r;
            """, _vis_check_args, timeout=15)
            if st_ok != "ok":
                visible_guard_armed = False
                raise CdpError(f"鼠标按下后页面或草稿状态发生变化（{st_ok}），按未知发送状态处理")

        try:
            page.click_point(
                snap["box"]["x"], snap["box"]["y"],
                guard=_visible_preclick_guard,
                post_press_guard=_visible_postpress_guard,
            )
        except Exception:
            if visible_guard_armed:
                visible_guard_armed = False
                try:
                    page.evaluate("if (typeof window !== 'undefined' && window.__cghSendGuardCleanup) window.__cghSendGuardCleanup()")
                except (CdpError, OSError):
                    pass
            raise
    else:
        raise SendNotTaken("发送按钮在点击前不可命中；未点击发送")

    def _read_post_snapshot():
        nonlocal visible_guard_armed
        guard_host(page)
        cur = page.evaluate("(() => {" + _MESSAGES_JS + _TEXT_JS + _SYNC_SHA256_JS + _CHIPS_JS + _CHIP_LABELS_FN + _UPLOADS_JS + _SEND_ENABLED_FN + """
            const _recNonEmptyAddedOrData = rc => {
                if (!rc) return false;
                if (rc.type === 'characterData') {
                    return !!((rc.target && rc.target.data) || '').replace(/[\\s\\u200b\\ufeff]+/g, '').length;
                }
                return [...(rc.addedNodes || [])].some(n => (
                    ((n.textContent || n.data || '').replace(/[\\s\\u200b\\ufeff]+/g, '').length > 0)
                    || (n.nodeType === 1 && n.hasAttribute && n.hasAttribute('data-inline-selection-pill'))
                ));
            };
            if (typeof window !== 'undefined' && window.__cghComposerObs) {
                try {
                    const recs = window.__cghComposerObs.takeRecords();
                    if (recs && recs.some(_recNonEmptyAddedOrData)) window.__cghComposerMutated = true;
                } catch (_) {}
            }
            if (typeof window !== 'undefined' && window.__cghCompParentObs) {
                try {
                    const precs = window.__cghCompParentObs.takeRecords();
                    const compSel = '#prompt-textarea, [contenteditable="true"], textarea';
                    const hasNonEmptyComp = n => {
                        if (!n || n.nodeType !== 1) return false;
                        const c = (n.matches && n.matches(compSel)) ? n : (n.querySelector && n.querySelector(compSel));
                        return !!(c && (c.textContent || '').replace(/[\\s\\u200b\\ufeff]+/g, '').length > 0);
                    };
                    if (precs && precs.some(rc => {
                        const c0 = window.__cghComp0;
                        if (c0 && c0.contains && rc.target !== c0 && c0.contains(rc.target)) return false;
                        if ([...(rc.addedNodes || [])].some(hasNonEmptyComp)) return true;
                        const t = rc.target;
                        const compEl = t && t.nodeType === 1
                            ? (t.closest ? t.closest(compSel) : null)
                            : (t && t.parentElement && t.parentElement.closest ? t.parentElement.closest(compSel) : null);
                        return !!(compEl && compEl !== c0 && _recNonEmptyAddedOrData(rc));
                    })) window.__cghComposerMutated = true;
                } catch (_) {}
            }
            const viol = ((typeof window !== 'undefined' && window.__cghSendViolation)
                || (typeof window !== 'undefined' && window.__cghComposerMutated ? 'composer_mutated' : null)
                || null);
            if (typeof window !== 'undefined' && window.__cghSendGuardCleanup) {
                try { window.__cghSendGuardCleanup(); } catch (_) {}
            }
            const el = """ + _COMPOSER + """;
            const send = """ + _SEND_BTN + """;
            const lt = _logical().trim();
            const u = _messages('user');
            const lastUser = u[u.length - 1];
            const userText = lastUser ? _messageText(lastUser.querySelector('[data-user-message-bubble]') || lastUser) : '';
            const heading = userText.match(/^\\s*#?\\s*Handoff\\s+(hf_\\d{8}_[a-z0-9]{6})\\b/);
            const jobIds = text => [...text.matchAll(/CGH_RESULT_(hf_\\d{8}_[a-z0-9]{6})\\b[\\s\\S]*?CGH_END_\\1\\b/g)].map(m => m[1]);
            return {
                len: el ? el.innerText.trim().length : -1,
                logical_len: lt.length,
                text: lt,
                chips: chips(),
                chip_labels: _chipLabels(),
                chip_hashes: _chipHashes(),
                uploads: _upBtns().length,
                upload_names: _upNames(),
                users: u.length,
                has_user_bubble: !!lastUser,
                user_job_ids: heading ? [heading[1]] : jobIds(userText),
                last_user_norm: userText.replace(/\\s+/g, ' ').trim().slice(0, 64),
                last_user_text: userText,
                url: location.pathname,
                stop: !!(""" + _STOP_BTN + """),
                send: !!send,
                enabled: _sendEnabled(send),
                guard_violation: viol,
            };
        })()""", timeout=20)
        visible_guard_armed = False
        raw = cur.pop("chip_labels", []) or []
        cur["sha"] = hashlib.sha256((cur.pop("text", "") or "").encode("utf-8")).hexdigest()
        cur["chip_ids"] = _parse_chip_ids(raw)
        cur["chip_hashes"] = cur.get("chip_hashes") or []
        return cur

    def _assert_post_unchanged(cur, label):
        if cur.get("guard_violation"):
            raise CdpError(f"{label}点击派发期间页面或草稿发生篡改（{cur['guard_violation']}），按未知发送状态处理")
        if cur["url"] != base["url"] and not cur["url"].startswith("/c/WEB:"):
            raise CdpError(f"{label}页面路径变为 {cur['url']}，按未知发送状态处理")
        if not cur.get("enabled"):
            raise CdpError(f"{label}发送按钮变为不可用，按未知发送状态处理")
        if cur["users"] != base["users"]:
            raise CdpError(f"{label}用户消息数量发生变化（{base['users']} → {cur['users']}），按未知发送状态处理")
        if cur["sha"] != snap_sha:
            raise CdpError(f"{label}正文内容发生变化，按未知发送状态处理")
        if cur.get("chip_hashes") != snap_chip_hashes or cur.get("chip_ids") != snap_chip_ids:
            raise CdpError(f"{label}文本卡片身份或预览发生变化，按未知发送状态处理")
        if cur["upload_names"] != snap_uploads:
            raise CdpError(f"{label}上传件列表发生变化（{snap_uploads} → {cur['upload_names']}），按未知发送状态处理")
        _check_expected_mode(cur.get("logical_len", 0), cur.get("chips", 0), CdpError,
                             min_len=max(1, int(snap_logical_len * 0.9)), exp_chips=exp_snap_chips)
        _verify_names(cur.get("upload_names") or [], CdpError)
        if cur["chips"] != base["chips"] or cur["uploads"] != base["uploads"] or cur["len"] != base["len"]:
            raise CdpError(f"{label}页面草稿状态发生变化，按未知发送状态处理")

    def _wait(sec, label):
        end = time.time() + sec
        while time.time() < end:
            time.sleep(0.5)
            cur = _read_post_snapshot()
            if _sent(cur):
                return True
            if _is_inflight_transition(cur):
                continue
            _assert_post_unchanged(cur, label)
        return False

    try:
        # 一旦派发过发送点击即跨入非幂等区：绝不再自动补点重投，也不按 SendNotTaken 撤销发送戳。
        if _wait(confirm * 2, "发送后"):
            return
        post2 = _read_post_snapshot()
        if _sent(post2):
            return
        if not _is_inflight_transition(post2):
            _assert_post_unchanged(post2, "发送后")
        diag = ""
        try:
            hints = page.evaluate("""(() => {
                const visible = e => { const r = e.getBoundingClientRect(); return getComputedStyle(e).visibility !== 'hidden' && getComputedStyle(e).display !== 'none' && r.width > 0 && r.height > 0; };
                return [...document.querySelectorAll('[role="dialog"],[role="alertdialog"],[role="alert"]')]
                    .filter(visible)
                    .map(e => (e.innerText || '').replace(/\\s+/g, ' ').trim())
                    .filter(Boolean)
                    .slice(0, 2)
                    .map(s => s.slice(0, 4096));
            })()""", timeout=10)
            if hints:
                clean_hints = [_redact_secrets(h)[:120] for h in hints]
                diag = f"；页面提示={clean_hints}"
        except (CdpError, OSError):
            pass
        raise CdpError(
            f"已派发发送点击，但 {confirm * 2}s 内输入框仍是 {post2['len']} 字"
            f"（文本附件 {post2['chips']}、上传件 {post2['uploads']}、发送可用={post2['enabled']}）、"
            f"没有新消息、没有 stop 按钮；按未知发送状态处理，绝不自动重投{diag}")
    finally:
        if visible_guard_armed:
            try:
                page.evaluate("if (typeof window !== 'undefined' && window.__cghSendGuardCleanup) window.__cghSendGuardCleanup()")
            except (CdpError, OSError):
                pass


CONV_URL_JS = """(() => {
  const m = location.pathname.match(/^\\/c\\/([^/]+)$/);
  if (!m) return null;
  let id;
  try { id = decodeURIComponent(m[1]); } catch (_) { return null; }
  return id && !/[:/]/.test(id) ? (location.origin + location.pathname) : null;
})()"""


def is_temporary_conversation_url(url):
    path = urlsplit(url or "").path
    return path.startswith("/c/") and ":" in unquote(path[3:])


def is_conversation_url(url):
    parsed = urlsplit(url or "")
    ident = unquote(parsed.path[3:]) if parsed.path.startswith("/c/") else ""
    return (parsed.scheme == "https" and parsed.netloc in CHATGPT_HOSTS
            and bool(ident) and ":" not in ident and "/" not in ident)


def canonical_conversation_url(url):
    if not url:
        return url
    parsed = urlsplit(str(url))
    if not parsed.scheme or not parsed.netloc:
        return str(url)
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"


_CONV_AND_TURN_JS = "(() => {" + _MESSAGES_JS + r"""
  const allowedHosts = """ + json.dumps(sorted(CHATGPT_HOSTS)) + r""";
  if (!allowedHosts.includes(location.host)) return {wrong_host: true, url: null};
  const m = location.pathname.match(/^\/c\/([^/]+)$/);
  let url = null;
  if (m) {
    try {
      const id = decodeURIComponent(m[1]);
      if (id && !/[:/]/.test(id)) url = location.origin + location.pathname;
    } catch (_) {}
  }
  if (!url) return {url: null};
  const u = _messages('user');
  const lastUser = u[u.length - 1];
  const userText = lastUser ? _messageText(lastUser.querySelector('[data-user-message-bubble]') || lastUser) : '';
  const heading = userText.match(/^\s*#?\s*Handoff\s+(hf_\d{8}_[a-z0-9]{6})\b/);
  const jobIds = text => [...text.matchAll(/CGH_RESULT_(hf_\d{8}_[a-z0-9]{6})\b[\s\S]*?CGH_END_\1\b/g)].map(mm => mm[1]);
  const _isCardBtn = b => /(?:移除粘贴的文本(?:附件)?|Remove\s+pasted\s+text(?:\s+attachment)?|在文本(?:字段|框)中显示|Show\s+in\s+text\s+(?:field|box)|查看粘贴|View\s+pasted)/i
    .test(((b.getAttribute('aria-label') || '') + ' ' + (b.textContent || '')).trim());
  const _GENERIC_CARD_LBL_RE = /^(?:Pasted(?:\s+text)?|粘贴(?:的文本(?:内容)?)?|移除粘贴的文本(?:附件)?|Remove\s+pasted\s+text(?:\s+attachment)?|在文本(?:字段|框)中显示|Show\s+in\s+text\s+(?:field|box)|查看粘贴|View\s+pasted)$/i;
  const _pastedEls = lastUser ? [...lastUser.querySelectorAll('[data-testid*="pasted"],[data-pasted-text],[data-testid="pasted-text-attachment"],[data-testid="text-attachment"]')]
    .filter(e => e.tagName !== 'IMG' && !/profile|avatar/i.test(e.getAttribute('data-testid') || '')) : [];
  const _cardBtns = lastUser ? [...lastUser.querySelectorAll('button,[role="button"]')].filter(_isCardBtn) : [];
  const hasCard = _pastedEls.length > 0 || _cardBtns.length > 0;
  const _pvSeen = new Set();
  const cardPreviews = [];
  for (const el of [..._pastedEls, ..._cardBtns]) {
    const lbl = (el.getAttribute && (el.getAttribute('aria-label') || '')).trim();
    const txt = _messageText(el).trim();
    for (const rawS of [lbl, txt]) {
      const s = rawS.replace(/\s+/g, ' ').trim();
      if (s && !_GENERIC_CARD_LBL_RE.test(s) && !_pvSeen.has(s)) {
        _pvSeen.add(s);
        cardPreviews.push(s.slice(0, 160));
      }
    }
  }
  return {
    url,
    users: u.length,
    has_user_bubble: !!lastUser,
    has_card: hasCard,
    card_previews: cardPreviews,
    user_job_ids: heading ? [heading[1]] : jobIds(userText),
    last_user_norm: userText.replace(/\s+/g, ' ').trim().slice(0, 64),
    last_user_text: userText,
  };
})()"""


def wait_conversation_url(page, timeout=60, expected_job_id=None, expected_prompt=None,
                          expected_prompt_prefix=None, expected_attachment=False,
                          expected_card_prompt=None, require_first_turn=False,
                          expected_url_path=None):
    """等服务端真 id，并在同一次原子快照里核验白名单宿主、路径与回合归属。"""
    norm_pfx = _normalize_injected_text(expected_prompt_prefix)[:24] if expected_prompt_prefix else ""
    norm_card_prompt = _normalize_injected_text(expected_card_prompt) if expected_card_prompt else ""
    want_path = _norm_url_path(expected_url_path) if expected_url_path else None
    check_turn = bool(expected_job_id or expected_prompt or norm_pfx or expected_attachment
                      or norm_card_prompt or require_first_turn or want_path)
    deadline = time.time() + timeout
    pending_reason = None
    while True:
        if check_turn:
            st = page.evaluate(_CONV_AND_TURN_JS)
            if isinstance(st, dict) and st.get("wrong_host"):
                raise WrongPage("等待对话 URL 期间页面离开白名单域名")
            url = st.get("url") if isinstance(st, dict) else None
            if url:
                guard_host(page)
                if not is_conversation_url(url):
                    raise CdpError(f"等待对话 URL 期间返回了非正式对话地址 {_redact_secrets(url)}")
                url = canonical_conversation_url(url)
                cur_path = _norm_url_path(urlsplit(url).path)
                if want_path and cur_path != want_path:
                    raise CdpError(f"等待对话 URL 期间跳转到路径 {cur_path}，与预期 {want_path} 不一致")
                users = st.get("users", 0)
                if users == 0:
                    pending_reason = f"目标对话 {url} 暂无用户消息"
                else:
                    if require_first_turn and users != 1:
                        raise CdpError(f"等待对话 URL 期间跳转到异常轮数对话 {url}（users={users}）")
                    if expected_job_id and expected_job_id not in (st.get("user_job_ids") or []):
                        raise CdpError(f"等待对话 URL 期间跳转对话 {url} 最新用户消息不含作业 {expected_job_id}")
                    if expected_prompt:
                        u_text = st.get("last_user_text") or st.get("last_user_norm") or ""
                        if not _content_matches_injected(u_text, expected_prompt):
                            raise CdpError(f"等待对话 URL 期间跳转对话 {url} 用户消息与本轮完整提示词不一致")
                    elif expected_attachment:
                        u_norm = st.get("last_user_norm") or ""
                        has_card = bool(st.get("has_card"))
                        generic_card = not u_norm or bool(re.match(r"^(?:Pasted(?:\s+text)?|粘贴(?:的文本(?:内容)?)?)$", u_norm, re.I))
                        if not has_card and generic_card:
                            raise CdpError(f"等待对话 URL 期间跳转对话 {url} 用户消息缺少文本附件卡片，疑似非本轮提交")
                        if not has_card and not generic_card:
                            raise CdpError(f"等待对话 URL 期间跳转对话 {url} 为纯文本消息，与本轮附件模式不一致")
                        if norm_card_prompt:
                            min_snip = min(16, len(norm_card_prompt))
                            matched_evidence = []
                            candidates = list(st.get("card_previews") or [])
                            if not generic_card:
                                candidates.append(st.get("last_user_text") or u_norm)
                            for pv in candidates:
                                clean_pv = _normalize_injected_text(re.sub(r"(?:\.\.\.|…)+$", "", pv or ""))
                                if not clean_pv:
                                    continue
                                if re.match(r"^(?:Pasted(?:\s+text)?|粘贴(?:的文本(?:内容)?)?)$", clean_pv, re.I):
                                    continue
                                if clean_pv not in norm_card_prompt or not norm_card_prompt.startswith(clean_pv):
                                    raise CdpError(f"等待对话 URL 期间跳转对话 {url} 文本附件卡片内容与本轮提示词不一致")
                                if len(clean_pv) >= min_snip:
                                    matched_evidence.append(clean_pv)
                            if not matched_evidence:
                                raise CdpError(
                                    f"等待对话 URL 期间跳转对话 {url} 缺少足够长度的可核验长提示词摘要证据"
                                )
                    elif norm_pfx:
                        u_norm = st.get("last_user_norm") or ""
                        if not u_norm.startswith(norm_pfx):
                            raise CdpError(f"等待对话 URL 期间跳转对话 {url} 用户消息与本轮提示词不一致")
                    return url
        else:
            url = page.evaluate(CONV_URL_JS)
            if url:
                guard_host(page)
                if not is_conversation_url(url):
                    raise CdpError(f"等待对话 URL 期间返回了非正式对话地址 {_redact_secrets(url)}")
                return canonical_conversation_url(url)
        if time.time() >= deadline:
            break
        time.sleep(min(0.5, max(0.0, deadline - time.time())))
    suffix = f"（{pending_reason}）" if pending_reason else ""
    raise CdpError(f"等待对话 URL 超时（{timeout}s），当前 {_redact_secrets(page.url())}{suffix}")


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
    url: location.origin + location.pathname,
    host: location.host,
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


def wait_new_turn(page, job_id, timeout=90, expected_url_path=None):
    """续聊场景下确认「这一发真的出去了」。

    新开会话可以靠 URL 从 / 变成 /c/<id> 来确认；续聊时 URL 压根不变，
    wait_conversation_url 会立刻返回，等于没检查。这里改看真实证据：
    已发送的最新用户消息含本作业标记，同时核验对话路径未离开目标会话。
    """
    want_path = (expected_url_path.rstrip("/") or "/") if expected_url_path else None
    deadline = time.time() + timeout
    while time.time() < deadline:
        guard_host(page)
        st = read_progress(page)
        guard_host(page)
        if want_path:
            cur_path = urlsplit(st.get("url") or "").path.rstrip("/") or "/"
            if cur_path != want_path:
                raise CdpError(f"等待续聊新回合期间页面路径变为 {cur_path}，与预期 {want_path} 不一致")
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


def read_image_state(page, before=(), min_side=256, max_images=None, expected_url_path=None, expected_users=None):
    """在同一次求值中读取共享生成状态与助手图片，并核验仍位于目标对话路径。"""
    guard_host(page)
    _require_url_path(page, expected_url_path, "读取生图状态")
    want_path = _norm_url_path(expected_url_path) if expected_url_path is not None else None
    res = page.call_fn("return (() => {" + _MESSAGES_JS + _IMAGE_URL_JS + """
      const _np = p => ((p || '/').replace(/\\/+$/, '') || '/');
      if (ARG.hosts && !ARG.hosts.includes(location.host)) {
        return {wrong_host: true, actual_host: location.host};
      }
      if (ARG.expected_url_path && _np(location.pathname) !== ARG.expected_url_path) {
        return {wrong_conversation: true, actual_path: location.pathname};
      }
      const userMsgs = _messages('user');
      if (ARG.expected_users !== null && userMsgs.length !== ARG.expected_users) {
        return {wrong_conversation: true, actual_path: location.pathname + '#users=' + userMsgs.length};
      }
      const progress = """ + _PROGRESS_JS + """;
      const _imgKey = u => {
        try {
          const pu = new URL(u, location.origin);
          if (/\\/backend-api\\/estuary\\/content/i.test(pu.pathname)) {
            const id = pu.searchParams.get('id');
            if (id) return 'estuary:' + id;
          }
          const mf = pu.pathname.match(/\\/(?:backend-api\\/)?files\\/([^/?#]+)/i);
          if (mf) return 'file:' + mf[1];
        } catch (_) {}
        return null;
      };
      const excluded = new Set(ARG.before);
      const excludedKeys = new Set();
      for (const b of ARG.before) { const k = _imgKey(b); if (k) excludedKeys.add(k); }
      userMsgs.forEach(m => m.querySelectorAll('img').forEach(i => {
        excluded.add(i.src);
        const k = _imgKey(i.src);
        if (k) excludedKeys.add(k);
      }));
      const _isExcluded = u => {
        if (excluded.has(u)) return true;
        const k = _imgKey(u);
        return !!(k && excludedKeys.has(k));
      };
      const candidates = new Map();
      const rank = i => i.complete
        ? (i.naturalWidth >= ARG.min && i.naturalHeight >= ARG.min ? 2 : 0) : 1;
      const lastRep = _lastReply();
      const repTargets = (ARG.expected_users !== null) ? (lastRep ? [lastRep] : []) : _messages('assistant');
      repTargets.forEach(m => m.querySelectorAll('img').forEach(i => {
        const generated = _imageURL(i.src)
          && (!/^blob:/.test(i.src || '') || /^(已生成(图片|图像)|Generated image)/.test(i.alt || ''));
        if (!generated || _isExcluded(i.src) || !_visible(i)) return;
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
      if (ARG.hosts && !ARG.hosts.includes(location.host)) {
        return {wrong_host: true, actual_host: location.host};
      }
      if (ARG.expected_url_path && _np(location.pathname) !== ARG.expected_url_path) {
        return {wrong_conversation: true, actual_path: location.pathname};
      }
      if (ARG.expected_users !== null && _messages('user').length !== ARG.expected_users) {
        return {wrong_conversation: true, actual_path: location.pathname + '#users=' + _messages('user').length};
      }
      return {...progress, images, images_available: usable.length,
        failed_images: selected.flatMap((i, n) => i.complete && (!i.naturalWidth || !i.naturalHeight)
          ? [{index: n + 1, error: 'image_load_failed', message: '页面图片加载失败'}] : []),
        pending_images: selected.filter(i => !i.complete).length};
    })();""", {"before": list(before), "min": min_side, "max": max_images,
                "hosts": sorted(CHATGPT_HOSTS), "expected_url_path": want_path,
                "expected_users": expected_users})
    if isinstance(res, dict) and res.get("wrong_host"):
        raise WrongPage(f"读取生图状态期间页面离开白名单域名：{res.get('actual_host')}")
    if isinstance(res, dict) and res.get("wrong_conversation"):
        raise CdpError(f"读取生图状态期间页面跳转到 {res.get('actual_path')}，与预期对话 {want_path} 不一致")
    guard_host(page)
    return res


def fetch_image(page, src, expected_url_path=None):
    """仅在原 ChatGPT 目标对话页面内取图，不读取或持久化凭证。"""
    guard_host(page)
    _require_url_path(page, expected_url_path, "页面取图")
    want_path = _norm_url_path(expected_url_path) if expected_url_path is not None else None
    res = page.call_fn("return (async () => {" + _IMAGE_URL_JS + """
      const _np = p => ((p || '/').replace(/\\/+$/, '') || '/');
      if (ARG.hosts && !ARG.hosts.includes(location.host)) {
        return {ok: false, why: 'wrong_host:' + location.host};
      }
      if (ARG.expected_url_path && _np(location.pathname) !== ARG.expected_url_path) {
        return {ok: false, why: 'wrong_conversation:' + location.pathname};
      }
      const u = new URL(ARG.src, location.href);
      if (!_imageURL(ARG.src))
        return {ok: false, why: 'image_url_not_allowed'};
      const r = await fetch(u.href, {credentials: 'same-origin'});
      if (ARG.hosts && !ARG.hosts.includes(location.host)) {
        return {ok: false, why: 'wrong_host:' + location.host};
      }
      if (ARG.expected_url_path && _np(location.pathname) !== ARG.expected_url_path) {
        return {ok: false, why: 'wrong_conversation:' + location.pathname};
      }
      if (!r.ok) return {ok: false, why: 'http_' + r.status};
      const ab = await r.arrayBuffer();
      if (ARG.hosts && !ARG.hosts.includes(location.host)) {
        return {ok: false, why: 'wrong_host:' + location.host};
      }
      if (ARG.expected_url_path && _np(location.pathname) !== ARG.expected_url_path) {
        return {ok: false, why: 'wrong_conversation:' + location.pathname};
      }
      const buf = new Uint8Array(ab);
      let s = ''; const chunk = 0x8000;
      for (let i = 0; i < buf.length; i += chunk)
        s += String.fromCharCode(...buf.subarray(i, i + chunk));
      return {ok: true, type: r.headers.get('content-type') || '', b64: btoa(s)};
    })();""", {"src": src, "hosts": sorted(CHATGPT_HOSTS), "expected_url_path": want_path}, timeout=180)
    if isinstance(res, dict) and str(res.get("why") or "").startswith("wrong_host:"):
        raise WrongPage(f"取图期间页面离开白名单域名：{res.get('why')}")
    if isinstance(res, dict) and str(res.get("why") or "").startswith("wrong_conversation:"):
        got_p = str(res["why"]).split(":", 1)[1]
        raise CdpError(f"取图期间页面跳转到 {got_p}，与预期对话 {want_path} 不一致")
    guard_host(page)
    return res


def save_failed_page(page, directory):
    guard_host(page)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    errs = []
    try:
        snapshot = _redact_obj(page.call('Accessibility.getFullAXTree', {}))
        (directory / 'failed-snapshot.txt').write_text(
            json.dumps(snapshot, ensure_ascii=False, indent=2), encoding='utf-8')
    except (CdpError, OSError) as e:
        errs.append(f"failed-snapshot.txt: {_redact_secrets(e)}")
    try:
        guard_host(page)
        mask_ok = bool(page.evaluate("""(() => {
            const sel = [
                '#prompt-textarea', '#prompt-textarea *',
                '[data-composer-markdown]', '[data-composer-markdown] *',
                '[contenteditable="true"]', '[contenteditable="true"] *',
                '[data-message-author-role]', '[data-message-author-role] *',
                '[data-conversation-role]', '[data-conversation-role] *',
                '[data-user-message-bubble]', '[data-user-message-bubble] *',
                '[data-message-id]', '[data-message-id] *',
                ':has(> [data-conversation-role="assistant"])', ':has(> [data-conversation-role="assistant"]) *',
                '[role="dialog"]', '[role="dialog"] *',
                '[role="alertdialog"]', '[role="alertdialog"] *',
                '[role="status"]', '[role="status"] *',
                '[role="alert"]', '[role="alert"] *',
                'textarea', 'input:not([type="file"]):not([type="button"]):not([type="submit"])',
            ].join(', ');
            const prev = document.getElementById('__cgh_redact_mask');
            if (prev) prev.remove();
            const st = document.createElement('style');
            st.id = '__cgh_redact_mask';
            st.textContent = sel + ' { color: transparent !important; -webkit-text-fill-color: transparent !important; text-shadow: 0 0 14px rgba(128,128,128,0.55) !important; filter: blur(8px) !important; }';
            (document.head || document.documentElement).appendChild(st);
            if (!st.isConnected || !st.sheet) return false;
            const savedInline = [];
            window.__cghRedactRestore = savedInline;
            const _csOk = cs => {
                if (!cs) return false;
                const flt = String(cs.filter || '');
                const bm = flt.match(/blur\\(\\s*([0-9.]+)px\\s*\\)/i);
                const blurPx = bm ? parseFloat(bm[1]) : 0;
                const col = String(cs.color || '');
                return blurPx >= 4 && (col === 'transparent' || col === 'rgba(0, 0, 0, 0)');
            };
            const els = [...document.querySelectorAll(sel)];
            for (const el of els) {
                const cs0 = (typeof getComputedStyle === 'function') ? getComputedStyle(el) : null;
                if (!_csOk(cs0)) {
                    if (el.style && typeof el.style.setProperty === 'function') {
                        savedInline.push({
                            el,
                            color: [el.style.getPropertyValue('color'), el.style.getPropertyPriority('color')],
                            wtfc: [el.style.getPropertyValue('-webkit-text-fill-color'), el.style.getPropertyPriority('-webkit-text-fill-color')],
                            ts: [el.style.getPropertyValue('text-shadow'), el.style.getPropertyPriority('text-shadow')],
                            flt: [el.style.getPropertyValue('filter'), el.style.getPropertyPriority('filter')],
                        });
                        el.style.setProperty('color', 'transparent', 'important');
                        el.style.setProperty('-webkit-text-fill-color', 'transparent', 'important');
                        el.style.setProperty('text-shadow', '0 0 14px rgba(128,128,128,0.55)', 'important');
                        el.style.setProperty('filter', 'blur(8px)', 'important');
                    }
                    const cs1 = (typeof getComputedStyle === 'function') ? getComputedStyle(el) : null;
                    if (!_csOk(cs1)) return false;
                }
            }
            return true;
        })()"""))
        if not mask_ok:
            raise CdpError("无法确认失败截图脱敏掩码已生效，已中止截图保存")
        shot = page.call('Page.captureScreenshot', {'format': 'webp'})
        (directory / 'failed-page.webp').write_bytes(base64.b64decode(shot['data']))
    except (CdpError, OSError) as e:
        errs.append(f"failed-page.webp: {_redact_secrets(e)}")
    finally:
        try:
            page.evaluate("""(() => {
                const s = document.getElementById('__cgh_redact_mask');
                if (s) s.remove();
                const saved = window.__cghRedactRestore || [];
                for (const item of saved) {
                    const el = item.el;
                    if (!el || !el.style) continue;
                    for (const [prop, [val, prio]] of [
                        ['color', item.color], ['-webkit-text-fill-color', item.wtfc],
                        ['text-shadow', item.ts], ['filter', item.flt],
                    ]) {
                        if (val) el.style.setProperty(prop, val, prio || '');
                        else el.style.removeProperty(prop);
                    }
                }
                window.__cghRedactRestore = null;
            })()""")
        except (CdpError, OSError):
            pass
    if errs:
        raise CdpError("保存失败现场不完整：" + "；".join(errs))


def attach_or_open(page_id, conversation_url, timeout=PAGE_TIMEOUT, on_reopen=None,
                   strict_url=False):
    """优先复用 submit 时那个标签页；被关掉了就用 conversation_url 重开一个。"""
    is_perm = bool(conversation_url and is_conversation_url(conversation_url))
    is_temp = bool(conversation_url and is_temporary_conversation_url(conversation_url))
    if strict_url and not is_perm:
        raise CdpError("会话 URL 不是受允许的正式对话地址；保留作业，未打开或续聊")
    want_path = (_norm_url_path(urlsplit(conversation_url).path)) if conversation_url else None
    if page_id and cdp.target_exists(page_id):
        page = None
        try:
            page = cdp.attach(page_id)
            guard_host(page)
            # 复用的标签页也要确认输入框在——它可能刚被导航走又回来，
            # 或者页面还在重建。不等就会在后面注入时撞上空的 composer。
            _wait(page, "!!" + _COMPOSER + "", "输入框就绪", timeout)
            guard_host(page)
            cur_url = page.url()
            cur_path = _norm_url_path(urlsplit(cur_url).path)
            if is_perm and cur_path != want_path:
                raise CdpError(f"复用的标签页当前位于 {cur_url}，与目标对话 {conversation_url} 不一致")
            if is_temp and not strict_url:
                if cur_path != want_path and not is_conversation_url(cur_url):
                    raise CdpError(f"复用的标签页当前位于 {cur_url}，既不是临时地址也不是已转正对话")
            return page, page_id, False
        except Exception:
            if page:
                page.close()
            raise                # target 还在：连接/UI 失败不能靠另开页面掩盖
    if not conversation_url:
        raise CdpError("既没有可用标签页，job.json 里也没有 conversation_url")
    if not is_perm:
        raise CdpError("没有可用标签页，且会话 URL 不是正式地址；保留作业，未另开页面")
    page, target_id = cdp.open_page(conversation_url, timeout=timeout, on_created=on_reopen)
    try:
        guard_host(page)
        # 会话内容是异步渲染的。刚打开就读会拿到 0 条消息 + 无停止按钮，
        # 看起来跟「已完成但没输出」一模一样，会误判。
        _wait(page, "(() => {" + _MESSAGES_JS + " return _messageCount() > 0; })()",
              "会话消息渲染", timeout=timeout)
        _wait(page, "!!" + _COMPOSER + "", "输入框就绪", timeout=timeout)
        guard_host(page)
        if want_path and _norm_url_path(urlsplit(page.url()).path) != want_path:
            raise CdpError(f"重开对话页实际落入 {page.url()}，与目标对话 {conversation_url} 不一致")
    except Exception:
        page.close()          # 只断 WS，标签页留着给人看现场
        raise
    return page, target_id, True
