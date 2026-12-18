import { initDashboard } from './proactive-dashboard.js';

// 这里的 enabled 只控制主动消息。控件 ID 与常规配置分开，保存时仅提交本页字段。
const groups = [
    ['发送时段', '频率与免打扰', [
        'slot_morning', 'slot_noon', 'slot_evening', 'default_daily_max',
        'active_chat_window_minutes', 'auto_enroll', 'gate_enabled',
    ]],
    ['消息生成', '模型与人设', [
        'provider_id', 'max_message_length',
        'persona_hint', 'persona_prompt_override',
    ]],
    ['会话总结', '触发方式与历史记录', [
        'idle_summarize_minutes', 'min_summarize_messages', 'summarize_cooldown_minutes',
        'ctx_max_age_hours', 'max_summaries', 'extract_buffer_limit',
    ]],
    ['心流与跟进', '计划、近况与语气', [
        'heartflow_injection_enabled', 'heartflow_tools_enabled', 'heartflow_window_minutes',
        'same_msg_hours', 'topic_ttl_days', 'jealous_after_days',
    ]],
    ['联网搜索', '仅在计划包含搜索词时使用', [
        'search_api_url', 'search_api_key', 'search_count',
    ]],
];

const labels = {
    enabled: '启用主动消息', default_daily_max: '默认每日问候上限',
    slot_morning: '早上', slot_noon: '中午', slot_evening: '晚上',
    active_chat_window_minutes: '聊天免打扰时长（分钟）', gate_enabled: '按重要程度决定是否发送',
    provider_id: '子 AI 模型 ID', min_summarize_messages: '总结所需最少消息数',
    summarize_cooldown_minutes: '总结冷却期（分钟）', ctx_max_age_hours: '上下文保留时长（小时）',
    heartflow_window_minutes: '心流随机触发窗口（分钟）', same_msg_hours: '重复消息最小间隔（小时）',
    max_summaries: '保留总结条数', heartflow_injection_enabled: '向主 AI 注入待办心流计划',
    heartflow_tools_enabled: '启用主 AI 心流工具',
};
const tips = {
    enabled: '保存后生效。开启前请核对自动加入设置和默认问候上限。',
    active_chat_window_minutes: '最近有私聊互动时，取消本次主动消息。',
    default_daily_max: '子 AI 根据会话动态调整每日上限为 1 次或 3 次。仅在没有有效判断时使用此默认值。',
    gate_enabled: '子 AI 按重要程度给出 50% 至 100% 的发送概率。',
    provider_id: '用于总结和生成主动消息，留空沿用当前会话模型。',
    heartflow_window_minutes: '至少 10 分钟，在此窗口内随机选择时间。',
    search_api_key: '留空保留原密钥。更换搜索地址后旧密钥会自动清空，请重新输入。',
};

function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
}

function inputFor(key, spec) {
    let input;
    if (Array.isArray(spec.options)) {
        input = element('select');
        spec.options.forEach((value, i) => input.add(new Option(spec.labels?.[i] ?? value, value)));
    } else if (spec.type === 'text') {
        input = element('textarea');
        input.rows = 2;
    } else {
        input = element('input');
        if (spec.secret || key === 'search_api_key') {
            input.type = 'password';
            input.autocomplete = 'new-password';
        } else if (spec.type === 'bool') {
            input.type = 'checkbox';
        } else if (spec.type === 'int') {
            input.type = 'number';
            input.min = key === 'heartflow_window_minutes' ? 10 : 1;
            input.max = ({ heartflow_window_minutes: 1440, same_msg_hours: 720, search_count: 50,
                max_message_length: 4096, extract_buffer_limit: 100, max_summaries: 1000 })[key] ?? 100000;
            input.step = 1;
            input.required = true;
        } else {
            input.type = 'text';
            if (key.startsWith('slot_')) {
                const time = '([01]?[0-9]|2[0-3]):[0-5][0-9]';
                input.pattern = `${time}-${time}`;
                input.placeholder = spec.default;
                input.required = true;
            }
        }
    }
    input.id = `pc_${key}`;
    input.name = key;
    return input;
}

export function initProactive(bridge, confirmAction) {
    const id = name => document.getElementById(name);
    const fields = id('pcFields');
    const entries = document.querySelectorAll('[data-page="proactive"]');
    const inputs = new Map();
    let locked = true;
    let delegated = false;
    let dirty = false;
    let saving = false;
    let pending = false;
    let revision = 0;
    let latest = null;
    let renderedSchema = '';
    let renderedConfig = '';
    let timer;
    const dashboard = initDashboard(bridge, confirmAction, refresh);

    function notice(message, kind = '') {
        id('pcFeedback').textContent = message;
        id('pcFeedback').dataset.kind = kind;
    }

    function controls() {
        fields.disabled = locked || saving;
        for (const input of inputs.values()) input.disabled = fields.disabled;
        id('pcSave').disabled = locked || saving || !dirty;
        id('pcSave').textContent = saving ? '保存中…' : '保存主动消息';
        id('pcUndo').disabled = locked || saving || !dirty;
        id('pcRetry').disabled = id('pcRefresh').disabled = pending || saving;
    }

    function setLock(reason, blockedStatus = null) {
        locked = !!reason;
        delegated = locked && blockedStatus?.enrollment?.target === 'standalone';
        dashboard.setStatus(delegated ? blockedStatus : locked ? null : latest);
        id('pcAlert').hidden = !locked;
        id('pcReason').textContent = reason;
        for (const entry of entries) {
            entry.disabled = locked && !delegated;
            entry.title = reason;
        }
        controls();
    }

    function makeField(key, spec) {
        const input = inputFor(key, spec);
        inputs.set(key, input);
        const title = labels[key] || spec.description || key;
        const hint = tips[key] ?? spec.hint;
        if (input.type === 'checkbox') {
            const row = element('label', 'switch-row');
            const copy = element('span', 'switch-text');
            copy.append(element('span', 't', title), element('span', 'd', hint));
            row.append(input, copy);
            return row;
        }
        const field = element('div', spec.type === 'text' ? 'field pc-wide' : 'field');
        const label = element('label', '', title);
        label.htmlFor = input.id;
        field.append(label, input);
        if (hint && !key.startsWith('slot_')) {
            const help = element('p', 'hint', hint);
            help.id = `${input.id}_hint`;
            input.setAttribute('aria-describedby', help.id);
            field.append(help);
        }
        return field;
    }

    function build(schema) {
        fields.replaceChildren();
        inputs.clear();
        fields.append(makeField('enabled', { type: 'bool' }));
        const grouped = new Set(['enabled', ...groups.flatMap(group => group[2])]);
        const extra = Object.keys(schema).filter(key => !grouped.has(key));
        for (const [title, subtitle, keys] of [...groups, ['其他设置', '', extra]]) {
            const present = keys.filter(key => schema[key]);
            if (!present.length) continue;
            const section = element('details', 'card pc-group');
            section.open = keys === groups[0][2];
            const heading = element('summary', '', title);
            heading.append(element('small', '', subtitle));
            const grid = element('div', 'pc-grid');
            const slots = element('div', 'pc-slots pc-wide');
            for (const key of present) {
                const field = makeField(key, schema[key]);
                (key.startsWith('slot_') ? slots : grid).append(field);
            }
            if (slots.childElementCount) {
                grid.prepend(slots, element('p', 'hint pc-wide', '使用 24 小时制，例如 08:00-10:00。每段的结束时间应晚于开始时间。'));
            }
            section.append(heading, grid);
            fields.append(section);
        }
    }

    function populate() {
        const { schema, config } = latest;
        const signature = JSON.stringify(schema);
        if (signature !== renderedSchema) {
            build(schema);
            renderedSchema = signature;
        }
        for (const [key, input] of inputs) {
            const value = config[key] ?? (key === 'enabled' ? latest.enabled ?? false : schema[key]?.default);
            input.setCustomValidity('');
            if (input.type === 'checkbox') input.checked = !!value;
            else if (input.type === 'password') {
                input.value = '';
                input.placeholder = value ? '已保存 · 留空保留' : '尚未设置';
            } else input.value = value ?? '';
        }
        renderedConfig = JSON.stringify(config);
        dirty = false;
        controls();
    }

    function apply(status, saved = false) {
        if (!status?.success || typeof status.blocked !== 'boolean') throw new Error(status?.error || '状态读取失败');
        if (!status.blocked && (!status.schema || !status.config)) throw new Error('配置不完整，请重新检查');
        id('pcState').textContent = status.blocked ? '已锁定' : status.running ? '运行中' : status.enabled ? '已启用 · 未运行' : '未启用';
        id('pcState').dataset.running = String(!status.blocked && !!status.running);
        id('pcUsers').textContent = `用户 ${status.users ?? 0} 人`;
        const {instances, connections} = status.onebot ?? {};
        id('pcAdapter').textContent = instances == null ? 'OneBot · 连接状态未知'
            : !instances ? 'OneBot · 未找到适配器'
            : connections == null ? `OneBot · ${instances} 个实例`
            : !connections ? 'OneBot · 未连接，暂停 QQ 发送'
            : `OneBot · ${instances} 个实例 · ${connections} 条 API 连接`;
        id('pcAdapter').dataset.offline = String(connections === 0);
        if (status.blocked) {
            const reason = status.reason || '检测到独立主动消息插件，内置主动消息已锁定。';
            setLock(status.enrollment?.target || !status.enrollment?.reason ? reason : `${reason} ${status.enrollment.reason}`, status);
            dirty = false;
            renderedConfig = '';
            latest = null;
            fields.replaceChildren();
            inputs.clear();
            renderedSchema = '';
            id('pcForm').hidden = true;
            notice('');
            return;
        }
        latest = status;
        if (saved || (!dirty && (JSON.stringify(status.config) !== renderedConfig || JSON.stringify(status.schema) !== renderedSchema))) {
            populate();
        }
        setLock('');
        if (saved) notice('主动消息配置已保存', 'success');
    }

    function schedule() {
        clearTimeout(timer);
        if (document.hidden) return;
        const interval = locked || id('proactivePage').classList.contains('active') ? 6000 : 30000;
        timer = setTimeout(refresh, interval);
    }

    async function refresh() {
        if (saving || pending) return;
        const current = ++revision;
        pending = true;
        controls();
        try {
            const status = await bridge.apiGet('proactive_status');
            if (current === revision) apply(status);
        } catch (error) {
            if (current === revision) {
                id('pcState').textContent = '状态未知';
                id('pcState').dataset.running = 'false';
                setLock(`主动消息暂时锁定，${error.message}`);
            }
        } finally {
            if (current === revision) {
                pending = false;
                controls();
                schedule();
            }
        }
    }

    function collect() {
        const config = {};
        let previousEnd = '';
        for (const [key, input] of inputs) {
            input.setCustomValidity('');
            if (key.startsWith('slot_') && input.validity.valid) {
                const [start, end] = input.value.split('-');
                if (start.padStart(5, '0') >= end.padStart(5, '0')) input.setCustomValidity('结束时间应晚于开始时间。');
                else if (start.padStart(5, '0') < previousEnd) input.setCustomValidity('请按早、中、晚顺序填写，时段不能重叠。');
                previousEnd = end.padStart(5, '0');
            }
            if (!input.checkValidity()) {
                const group = input.closest('details');
                if (group) group.open = true;
                input.reportValidity();
                return null;
            }
            if (input.type === 'checkbox') config[key] = input.checked;
            else if (key === 'default_daily_max') config[key] = Number(input.value);
            else if (input.type === 'number') config[key] = input.valueAsNumber;
            else if (input.type === 'password') config[key] = input.value.trim() || latest.config[key] || '';
            else config[key] = input.value;
        }
        return config;
    }

    fields.addEventListener('input', event => {
        if (locked || saving) return;
        event.target.setCustomValidity('');
        dirty = true;
        const url = inputs.get('search_api_url');
        const key = inputs.get('search_api_key');
        if (url && key && latest.config.search_api_key && !key.value.trim()
                && url.value.trim() !== (latest.config.search_api_url || '').trim()) {
            notice('搜索地址已更换，保存后将清空原密钥。如需使用，请重新输入。', 'error');
        } else notice('有未保存的更改');
        controls();
    });
    id('pcUndo').addEventListener('click', () => {
        if (locked || saving || !latest) return;
        populate();
        notice('已恢复上次保存的配置');
    });
    id('pcForm').addEventListener('submit', async event => {
        event.preventDefault();
        if (locked || saving || !dirty || !latest) return;
        const config = collect();
        if (!config) return;
        // 保存前发起的状态查询可能在写入完成之后才返回，丢弃旧结果。
        revision++;
        pending = false;
        saving = true;
        controls();
        try {
            const result = await bridge.apiPost('proactive_save', { config });
            apply(result, true);
        } catch (error) {
            notice(error.message || '保存失败，请重试', 'error');
        } finally {
            saving = false;
            controls();
            if (dirty) refresh();
            else schedule();
        }
    });
    id('pcRefresh').addEventListener('click', refresh);
    id('pcRetry').addEventListener('click', refresh);
    document.addEventListener('visibilitychange', () => document.hidden ? clearTimeout(timer) : refresh());
    window.addEventListener('pagehide', () => clearTimeout(timer));
    refresh();
    return { canOpen: () => !locked || delegated, refresh, leave: dashboard.leave };
}
