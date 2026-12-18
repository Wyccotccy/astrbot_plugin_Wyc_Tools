// 私聊资料仅在用户主动打开管理页时读取。状态轮询不触发数据请求。
function node(tag, cls, text) {
    const el = document.createElement(tag);
    el.className = cls || '';
    el.textContent = text ?? '';
    return el;
}

function button(text, action, cls = 'btn-ghost') {
    const el = node('button', `btn btn-sm ${cls}`, text);
    el.type = 'button';
    el.addEventListener('click', action);
    return el;
}

function input(label, placeholder = '', type = 'text') {
    const el = node('input');
    el.type = type;
    el.autocomplete = 'off';
    el.placeholder = placeholder;
    el.setAttribute('aria-label', label);
    return el;
}

function identify(user) {
    return user.name ? `${user.name} · ${user.umo}` : user.umo;
}

function result(data) {
    if (!data || data.success === false || data.error) throw new Error(data?.error || '操作失败，请刷新重试');
    return data;
}

export function initDashboard(bridge, confirmAction, refreshStatus) {
    const id = name => document.getElementById(name);
    const tabs = id('pcSections');
    const dashboard = id('pcDashboard');
    const body = id('pcDashBody');
    const message = id('pcDashNotice');
    const enroll = id('pcEnroll');
    const bot = id('pcEnrollBot');
    const peer = id('pcEnrollPeer');
    const submit = id('pcEnrollSubmit');
    let botOptions = '';
    let status = null;
    let section = 'settings';
    let revision = 0;
    let working = false;
    let filter = '';
    const picker = id('pcFriends');
    const choose = id('pcChooseFriend');
    const findFriend = id('pcFriendSearch');
    let friends = [];
    let friendPage = 0;
    let friendRequest = 0;
    const migration = id('pcMigration');
    const preview = id('pcMigrationPreview');
    const execute = id('pcMigrate');
    const accountList = id('pcMigrationAccounts');
    const mappings = new Map();
    let snapshot = null;
    let previewing = false;

    function show(text, error = false) {
        message.textContent = text;
        message.dataset.error = String(error);
    }

    function visible() {
        return status && !document.hidden && !dashboard.hidden && id('proactivePage').classList.contains('active');
    }

    function enrollment() {
        const data = status?.enrollment;
        const target = status?.blocked ? 'standalone' : 'builtin';
        const bots = Array.isArray(data?.bots) ? data.bots.filter(b => b?.platform && b.account) : [];
        const reason = !status?.blocked && !status?.enabled ? '请先在消息配置中启用主动消息并保存。'
            : data?.reason || (data?.target !== target ? '当前暂不可添加好友。'
                : !bots.length ? '暂无已连接的机器人，请连接 OneBot 后重试。' : '');
        return { target, bots, reason };
    }

    const botId = b => JSON.stringify([String(b.platform), String(b.account)]);
    function clearFriends() {
        friendRequest++;
        friends = [];
        friendPage = 0;
        picker.hidden = true;
        findFriend.value = '';
        id('pcFriendList').replaceChildren();
        id('pcFriendStatus').textContent = '';
        choose.textContent = '选择好友';
        choose.setAttribute('aria-expanded', 'false');
    }

    function renderFriends() {
        const key = findFriend.value.trim().toLowerCase();
        const matches = friends.filter(f => `${f.name} ${f.peer}`.toLowerCase().includes(key));
        const offset = friendPage * 8;
        const list = id('pcFriendList');
        list.replaceChildren();
        for (const friend of matches.slice(offset, offset + 8)) {
            const pick = button(friend.name || '未命名好友', () => {
                peer.value = String(friend.peer);
                clearFriends();
                peer.focus();
            });
            pick.append(node('small', '', friend.peer));
            list.append(pick);
        }
        id('pcFriendStatus').textContent = matches.length
            ? `${offset + 1}–${Math.min(offset + 8, matches.length)} / ${matches.length} 位好友`
            : key ? '没有匹配的好友' : '暂无好友';
        id('pcFriendPrev').disabled = !friendPage;
        id('pcFriendNext').disabled = offset + 8 >= matches.length;
    }

    findFriend.addEventListener('input', () => { friendPage = 0; renderFriends(); });
    id('pcFriendPrev').addEventListener('click', () => { friendPage--; renderFriends(); });
    id('pcFriendNext').addEventListener('click', () => { friendPage++; renderFriends(); });
    bot.addEventListener('change', () => { clearFriends(); peer.value = ''; });
    choose.addEventListener('click', async () => {
        if (!visible() || working || enroll.hidden) return;
        if (!picker.hidden) return clearFriends();
        const { target, bots, reason } = enrollment();
        const selected = bots.find(b => botId(b) === bot.value);
        if (!selected || reason) return show(reason || '请先选择机器人。', true);
        const request = ++friendRequest;
        choose.textContent = '收起名单';
        choose.setAttribute('aria-expanded', 'true');
        picker.hidden = false;
        findFriend.disabled = true;
        id('pcFriendPrev').disabled = id('pcFriendNext').disabled = true;
        id('pcFriendStatus').textContent = '正在读取好友…';
        try {
            const data = result(await bridge.apiPost('proactive_friends', {
                target, platform: String(selected.platform), account: String(selected.account),
            }));
            if (request !== friendRequest || !visible()) return;
            friends = data.friends || [];
            findFriend.disabled = false;
            renderFriends();
            findFriend.focus();
        } catch (error) {
            if (request !== friendRequest || !visible()) return;
            clearFriends();
            show(error.message, true);
        }
    });

    function migrationNotice(text, error = false) {
        const notice = id('pcMigrationNotice');
        notice.textContent = text;
        notice.dataset.error = String(error);
    }

    function clearMigration() {
        previewing = false;
        snapshot = null;
        mappings.clear();
        accountList.replaceChildren();
        id('pcMigrationSummary').replaceChildren();
        id('pcMigrationDetails').hidden = true;
        execute.disabled = true;
        migrationNotice('');
    }

    function accountsFor(platform) {
        return [...new Set(enrollment().bots.filter(b => b.platform === platform).map(b => String(b.account)))];
    }

    function syncMigration() {
        migration.hidden = !status || status.blocked || section !== 'users';
        preview.disabled = working || previewing || migration.hidden;
        if (!snapshot || migration.hidden) return;
        let missing = !enrollment().bots.length;
        let incomplete = false;
        for (const [platform, control] of mappings) {
            const accounts = accountsFor(platform);
            const current = JSON.stringify(accounts);
            if (control.dataset.options !== current) {
                const previous = control.value;
                control.dataset.options = current;
                control.replaceChildren(new Option(accounts.length ? '请选择在线机器人' : '此平台暂无在线机器人', ''));
                for (const account of accounts) control.add(new Option(account, account));
                if (accounts.length === 1) control.value = accounts[0];
                else if (accounts.includes(previous)) control.value = previous;
            }
            control.disabled = working || !accounts.length;
            if (!accounts.length) missing = true;
            if (!accounts.includes(control.value)) incomplete = true;
        }
        const reason = !snapshot.add ? '没有可新增的用户。' : missing ? '请连接每个来源平台对应的机器人后再迁移。'
            : incomplete ? '请为每个来源平台选择机器人账号。' : '';
        execute.disabled = working || !!reason;
        if (!working) migrationNotice(reason, missing);
    }

    preview.addEventListener('click', async () => {
        if (!visible() || migration.hidden || preview.disabled) return;
        const current = revision;
        clearMigration();
        previewing = true;
        syncEnrollment();
        body.inert = true;
        migrationNotice('正在读取独立版数据统计…');
        try {
            const data = result(await bridge.apiGet('proactive_migration_preview'));
            if (current !== revision || !visible()) return;
            if (!data.available) return migrationNotice(data.reason || '未找到可迁移的数据。');
            if (!data.stamp || !Array.isArray(data.platforms)) throw new Error('迁移预览不完整，请重新预览。');
            snapshot = { stamp: data.stamp, add: Number(data.add) || 0 };
            for (const [label, key] of [['可新增','add'], ['来源用户','users'], ['已存在','existing'],
                ['总结','summaries'], ['计划','plans'], ['WebChat','webchat']]) {
                const chip = node('div', '', label);
                chip.prepend(node('strong', '', String(Number(data[key]) || 0)));
                id('pcMigrationSummary').append(chip);
            }
            for (const platform of new Set(data.platforms)) {
                const label = node('label', '', `来源平台 · ${platform}`);
                const control = node('select');
                control.dataset.platform = platform;
                control.addEventListener('change', syncMigration);
                mappings.set(platform, control);
                label.append(control);
                accountList.append(label);
            }
            id('pcMigrationDetails').hidden = false;
        } catch (error) {
            if (current === revision && visible()) migrationNotice(error.message, true);
        } finally {
            if (current === revision) {
                previewing = false;
                body.inert = working;
                syncEnrollment();
            }
        }
    });

    execute.addEventListener('click', async () => {
        if (!snapshot || !visible() || migration.hidden || execute.disabled) return;
        const current = revision;
        const { stamp, add } = snapshot;
        const choices = [...mappings].map(([platform, control]) => [platform, control.value]);
        const bindings = choices.map(([platform, account]) => `${platform} → ${account}`).join('、');
        working = true;
        body.inert = true;
        syncEnrollment();
        try {
            const accepted = await confirmAction(
                `确认先备份再迁移 ${add} 位新增用户？${bindings ? `账号绑定为 ${bindings}。` : ''}保留已有用户、设置和原目录，不自动开启主动消息。`,
                { title: '确认备份并迁移', okText: '备份并迁移', danger: false },
            );
            if (!accepted || current !== revision || !visible() || !snapshot) return;
            if (!enrollment().bots.length || choices.some(([p, a]) => !accountsFor(p).includes(a) || mappings.get(p).value !== a)) {
                throw new Error('机器人连接已变化，请重新预览。');
            }
            migrationNotice('正在备份并迁移…');
            const response = result(await bridge.apiPost('proactive_migrate', { stamp, accounts: Object.fromEntries(choices) }));
            if (current !== revision || !visible()) return;
            clearMigration();
            migrationNotice(response.message || '迁移完成');
            filter = '';
            if (status.enabled) await loadOverview(++revision);
            refreshStatus();
        } catch (error) {
            if (current === revision && visible()) {
                clearMigration();
                migrationNotice(error.message, true);
            }
        } finally {
            working = false;
            body.inert = false;
            syncEnrollment();
        }
    });

    function syncEnrollment() {
        syncMigration();
        enroll.hidden = !status || !['users', 'standalone'].includes(section);
        const { target, bots, reason } = enrollment();
        const disabled = enroll.hidden || !!reason || working || previewing;
        if (disabled && !picker.hidden) clearFriends();
        id('pcEnrollFields').disabled = disabled;
        submit.disabled = disabled;
        if (enroll.hidden) return;
        const signature = JSON.stringify(bots.map(botId));
        if (signature !== botOptions) {
            const previous = bot.value;
            clearFriends();
            botOptions = signature;
            bot.replaceChildren(new Option(bots.length ? '选择机器人' : '暂无连接', ''));
            for (const b of bots) bot.add(new Option(`${b.account} · ${b.platform}`, botId(b)));
            if (bots.some(b => botId(b) === previous)) bot.value = previous;
            else if (bots.length === 1) bot.value = botId(bots[0]);
            if (previous && previous !== bot.value) peer.value = '';
        }
        id('pcEnrollHint').textContent = (target === 'standalone'
            ? '添加到独立主动陪伴，不启用内置主动消息。' : '添加到内置主动消息。')
            + '仅限所选机器人的 QQ 好友，添加后不会立即发送。子 AI 自动判断每日问候上限，已添加或已关闭的用户不会被覆盖。';
        id('pcEnrollReason').textContent = reason;
        id('pcEnrollReason').hidden = !reason;
    }

    enroll.addEventListener('submit', async event => {
        event.preventDefault();
        if (!visible() || working || enroll.hidden) return;
        const { target, bots, reason } = enrollment();
        if (reason) return show(reason, true);
        const selected = bots.find(b => botId(b) === bot.value);
        if (!selected) return show('请选择已连接的机器人。', true);
        const qq = peer.value.trim();
        if (!/^[1-9]\d{4,11}$/.test(qq)) return show('QQ 号须为 5 至 12 位数字，首位非 0。', true);
        if (qq === String(selected.account)) return show('请填写好友的 QQ 号，不能填写机器人自己的账号。', true);
        const current = revision;
        const platform = String(selected.platform);
        const account = String(selected.account);
        const destination = target === 'standalone' ? '独立主动陪伴' : '内置主动消息';
        working = true;
        body.inert = true;
        syncEnrollment();
        try {
            const accepted = await confirmAction(
                `将好友 QQ ${qq} 添加到${destination}，由机器人 ${account}（${platform}）问候。子 AI 自动判断每日上限，添加后不会立即发送。`,
                { title: '确认添加并启用', okText: '添加并启用', danger: false },
            );
            if (!accepted || current !== revision || !visible() || enroll.hidden) return;
            const now = enrollment();
            if (now.reason || now.target !== target || !now.bots.some(b => botId(b) === botId(selected))) {
                show('机器人或插件状态已变化，请重新选择。', true);
                return;
            }
            show('正在添加好友…');
            const response = result(await bridge.apiPost('proactive_enroll', {
                target, platform, account, peer: qq,
            }));
            if (current !== revision || !visible()) return;
            peer.value = '';
            clearMigration();
            filter = '';
            const notice = response.message || '添加成功';
            if (target === 'builtin') await loadOverview(++revision, notice);
            else show(notice);
            refreshStatus();
        } catch (error) {
            if (current === revision && visible()) show(error.message, true);
        } finally {
            working = false;
            body.inert = false;
            syncEnrollment();
        }
    });

    function select(next) {
        const current = ++revision;
        clearMigration();
        clearFriends();
        body.inert = working;
        if (status?.blocked) next = 'standalone';
        section = next;
        tabs.hidden = !status || status.blocked;
        for (const tab of tabs.querySelectorAll('[data-pc]')) {
            tab.disabled = tabs.hidden;
            tab.setAttribute('aria-pressed', String(tab.dataset.pc === next));
        }
        id('pcForm').hidden = !status || next !== 'settings';
        dashboard.hidden = !status || next === 'settings';
        syncEnrollment();
        body.replaceChildren();
        show('');
        if (!visible() || next === 'standalone') return;
        if (next === 'search') renderSearch();
        else if (!status.enabled) {
            if (next !== 'users') body.append(node('p', 'pc-copy', '请先在消息配置中启用主动消息并保存。'));
        }
        else loadOverview(current);
    }

    function leave() {
        filter = '';
        peer.value = '';
        if (section !== 'settings') select('settings');
    }

    async function post(route, payload, { confirm, done, refresh = true } = {}) {
        if (working || !visible() || status.blocked) return;
        const current = revision;
        working = true;
        syncEnrollment();
        body.inert = true;
        try {
            if (confirm && !await confirmAction(confirm.text, confirm.options)) return;
            if (revision !== current || !visible()) return;
            show('正在处理…');
            const data = result(await bridge.apiPost(route, payload));
            if (revision !== current || !visible()) return;
            const notice = done?.(data) || '操作已完成';
            if (refresh) await loadOverview(++revision, notice);
            else show(notice);
        } catch (error) {
            if (revision === current && visible()) show(error.message, true);
        } finally {
            working = false;
            body.inert = false;
            syncEnrollment();
        }
    }

    function renderSearch() {
        const row = node('div', 'btn-row');
        const query = input('测试搜索词', '输入要搜索的关键词', 'search');
        const output = node('div', 'pc-copy pc-scroll');
        const run = () => {
            if (!query.value.trim()) return show('请填写搜索词', true);
            output.textContent = '';
            post('proactive_search_test', { query: query.value.trim() }, {
                refresh: false,
                done(data) {
                    output.textContent = data.result || '没有返回内容';
                    return '搜索测试已完成';
                },
            });
        };
        query.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.isComposing) run(); });
        row.append(query, button('测试搜索', run, ''));
        body.append(node('h2', 'section-title', '联网搜索测试'),
            node('p', 'hint', '使用已保存的接口和密钥。搜索词会发送到该接口，结果只在这里显示。'), row, output);
    }

    function renderUser(user) {
        const card = node('details', 'pc-record');
        const title = node('summary', '', `${user.enabled ? '已启用' : '已暂停'} · ${identify(user)}`);
        const limit = user.daily_max ?? status.config?.default_daily_max ?? 1;
        title.append(node('p', 'hint', `子 AI 自动判断 · 当前上限每天 ${limit} 次 · 今日已发 ${user.asks_sent_today ?? 0} 次 · 最近互动 ${user.last_activity || '无'}`));
        const actions = node('div', 'btn-row');
        const umo = user.umo;
        const test = button('发送测试消息', () => {
            if (!user.enabled || !status?.enabled || status.onebot?.connections === 0) return;
            post('proactive_user_test', { umo }, {
                confirm: { text: `将通过正式私聊通道向 ${identify(user)} 发送一条测试问候。确认发送吗？`,
                    options: { title: '确认测试接收人', okText: '发送一条', danger: false } },
                refresh: false,
                done: data => data.submitted ? '已提交单人测试任务，请在会话中核对送达情况。' : '未提交测试任务',
            });
        });
        test.dataset.pcTest = String(!!user.enabled);
        test.disabled = !user.enabled || status.onebot?.connections === 0;
        const history = node('div', 'pc-scroll');
        actions.append(
            button(user.enabled ? '暂停问候' : '启用问候', () => post('proactive_user_toggle', { umo })),
            button('查看最近私聊', () => post('proactive_chat_history', { umo, count: 20 }, {
                refresh: false,
                done(data) {
                    history.replaceChildren(node('p', 'hint', `机器人 ${data.bot_qq || '未知'} · 最近 ${data.count ?? 0} 条`));
                    for (const item of data.messages || []) {
                        history.append(node('p', 'pc-copy', `${item.time} ${item.role === 'bot' ? '机器人' : '用户'}  ${item.text}`));
                    }
                    return '已读取最近私聊';
                },
            })), test,
            button('清空数据', () => post('proactive_user_clear', { umo }, {
                confirm: { text: `确定清空 ${identify(user)} 的总结、话题、兴趣、对话缓冲、心流计划、留言与待同步消息吗？此操作不可撤销。`,
                    options: { title: '清空用户数据', okText: '确认清空' } },
            }), 'btn-danger-ghost'),
        );
        const details = node('div', 'pc-copy');
        const slots = (user.slots_today || []).map(s => `${s.slot} ${s.time} ${s.status}`);
        details.textContent = [slots.join('  ·  '),
            `最近问候 ${user.last_ask || '无'} · 连续未回复 ${user.streak ?? 0} 天 · 待同步 ${user.pending_sync_count ?? 0} 条`,
            `总结 ${user.summaries_count ?? 0} 次 · 缓冲 ${user.buffer_count ?? 0} 条 · 消耗 ${user.token_stats?.total ?? 0} tokens`,
            user.topics?.length && `跟进话题  ${user.topics.join('、')}`,
            user.interests?.length && `兴趣  ${user.interests.join('、')}`,
            ...(user.recent_summaries || []),
        ].filter(Boolean).join('\n');
        card.append(title, details, actions, history);
        card.addEventListener('toggle', () => { if (!card.open) history.replaceChildren(); });
        return card;
    }

    function renderPlan(user, plan) {
        const card = node('details', 'pc-record');
        const title = node('summary', '', `${plan.window} · ${identify(user)}`);
        title.append(node('p', 'hint', `${plan.skip ? '已跳过' : '待发送'} · ${plan.note || '暂无备注'}`));
        const editor = node('div', 'pc-edit');
        const trigger = input('新触发时间', '留空保留原时间，支持 YYYY-MM-DD HH:MM 或 HH:MM');
        const note = node('textarea');
        note.value = plan.note || '';
        note.maxLength = 300;
        const query = input('搜索词', '留空关闭搜索');
        query.value = plan.search_query || '';
        query.maxLength = 120;
        for (const [name, control] of [['新触发时间', trigger], ['计划备注', note], ['搜索词', query]]) {
            const label = node('label', '', name);
            label.append(control);
            editor.append(label);
        }
        const target = { umo: user.umo, plan_id: plan.id };
        const actions = node('div', 'btn-row');
        actions.append(button('保存计划', () => post('proactive_plan_update', {
            ...target, trigger_time: trigger.value.trim(), note: note.value.trim(), search_query: query.value.trim(),
        }), ''), button('删除计划', () => post('proactive_plan_delete', target, {
            confirm: { text: `确定删除 ${identify(user)} 在 ${plan.window} 的计划吗？`, options: { title: '删除计划', okText: '删除' } },
        }), 'btn-danger-ghost'));
        if (plan.skip) editor.append(node('p', 'hint', '保存后，尚未到期的计划将重新生效。'));
        card.append(title, editor, actions);
        return card;
    }

    async function loadOverview(current, notice = '') {
        if (!visible() || status.blocked) return;
        show('正在读取…');
        try {
            const data = result(await bridge.apiGet('proactive_overview'));
            if (revision !== current || !visible()) return;
            if (data.enabled === false) {
                body.replaceChildren();
                show('请先启用主动消息并保存。');
                return;
            }
            const users = data.users || [];
            const plans = section === 'plans';
            const rows = plans ? users.flatMap(u => (u.plans || []).map(plan => [u, plan])) : users.map(u => [u]);
            const list = node('div', 'pc-stack');
            const top = node('div', 'btn-row');
            const search = input('筛选用户', '搜索昵称、会话 ID 或计划备注', 'search');
            search.value = filter;
            const draw = () => {
                filter = search.value;
                const key = filter.trim().toLowerCase();
                const matches = rows.filter(([u, p]) => `${identify(u)} ${p?.note || ''}`.toLowerCase().includes(key));
                list.replaceChildren();
                if (!matches.length) list.append(node('p', 'hint', key ? '没有匹配项' : plans ? '暂无待处理计划' : '暂无用户'));
                let offset = 0;
                function more() {
                    for (const [u, p] of matches.slice(offset, offset + 20)) list.append(plans ? renderPlan(u, p) : renderUser(u));
                    offset += 20;
                    if (offset < matches.length) {
                        const next = button(`加载更多 · 剩余 ${matches.length - offset} 项`, () => { next.remove(); more(); });
                        list.append(next);
                    }
                }
                more();
            };
            search.addEventListener('input', draw);
            top.append(search, button('刷新列表', () => select(section)));
            const heading = plans ? `心流计划 · ${rows.length} 项` : `用户管理 · ${users.length} 人`;
            body.replaceChildren(node('h2', 'section-title', heading), top, list);
            draw();
            show(notice);
        } catch (error) {
            if (revision !== current || !visible()) return;
            body.replaceChildren(button('重新读取', () => select(section)));
            show(`${notice} ${error.message}`.trim(), true);
        }
    }

    for (const tab of tabs.querySelectorAll('[data-pc]')) tab.addEventListener('click', () => {
        if (!status || status.blocked || working || section === tab.dataset.pc) return;
        filter = '';
        select(tab.dataset.pc);
    });
    document.addEventListener('visibilitychange', () => { if (document.hidden) leave(); });
    window.addEventListener('pagehide', leave);
    return {
        leave,
        setStatus(next) {
            const reset = !next || !status || next.blocked !== status.blocked;
            const enabledChanged = next?.enabled !== status?.enabled;
            status = next;
            if (reset) {
                filter = '';
                peer.value = '';
                botOptions = '';
                bot.replaceChildren();
                select('settings');
            } else if (enabledChanged && ['users', 'plans'].includes(section)) {
                select(section);
            } else {
                syncEnrollment();
                for (const test of body.querySelectorAll('[data-pc-test]')) {
                    test.disabled = test.dataset.pcTest !== 'true' || status.onebot?.connections === 0;
                }
            }
        },
    };
}
