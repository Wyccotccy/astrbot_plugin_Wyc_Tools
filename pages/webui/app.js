if (!window.AstrBotPluginView && !window.AstrBotPluginPage) {
(function attachAstrBotPluginPageBridge() {
  const CHANNEL = "astrbot-plugin-page";
  const SELF_ORIGIN = window.location.origin;
  const pendingRequests = new Map();
  let requestCounter = 0;
  let context = null;
  let parentOrigin = null;
  let resolveReady;
  const readyPromise = new Promise((resolve) => {
    resolveReady = resolve;
  });

  function getTargetOrigin() {
    if (typeof parentOrigin === "string" && parentOrigin && parentOrigin !== "null") { return parentOrigin; }
    if (SELF_ORIGIN !== "null") { return SELF_ORIGIN; }
    return "*";
  }

  function isAllowedParentOrigin(origin) {
    if (typeof origin !== "string" || !origin) { return false; }
    if (parentOrigin) { return origin === parentOrigin; }
    if (SELF_ORIGIN === "null") { return true; }
    return origin === SELF_ORIGIN;
  }

  function send(kind, payload) {
    window.parent.postMessage({ channel: CHANNEL, kind: kind, ...(payload || {}) }, getTargetOrigin());
  }

  function makeRequest(action, payload) {
    return new Promise((resolve, reject) => {
      requestCounter += 1;
      var requestId = "plugin_req_" + requestCounter;
      pendingRequests.set(requestId, { resolve: resolve, reject: reject });
      send("request", { requestId: requestId, action: action, ...(payload || {}) });
      // 30 秒超时：宿主无响应时 reject 并清理，避免 pendingRequests 泄漏
      setTimeout(function() {
        if (pendingRequests.has(requestId)) {
          pendingRequests.delete(requestId);
          reject(new Error("Plugin bridge request timeout."));
        }
      }, 30000);
    });
  }

  function applyContext(nextContext) {
    if (!nextContext || typeof nextContext !== "object") { return; }
    context = { ...(context || {}), ...nextContext };
    if (resolveReady) { resolveReady(context); resolveReady = null; }
  }

  window.addEventListener("message", function(event) {
    if (event.source !== window.parent) { return; }
    if (!isAllowedParentOrigin(event.origin)) { return; }
    if (!parentOrigin) { parentOrigin = event.origin; }
    var msg = event.data;
    if (!msg || msg.channel !== CHANNEL) { return; }
    if (msg.kind === "context") { applyContext(msg.context); return; }
    if (msg.kind === "response") {
      var p = pendingRequests.get(msg.requestId);
      if (!p) { return; }
      pendingRequests.delete(msg.requestId);
      if (msg.ok) { p.resolve(msg.data); }
      else { p.reject(new Error(msg.error || "Plugin bridge request failed.")); }
    }
  });

  window.AstrBotPluginPage = {
    ready: function() { return readyPromise; },
    getContext: function() { return context; },
    getLocale: function() { return (context && context.locale) || "zh-CN"; },
    apiGet: function(endpoint, params) { return makeRequest("api:get", { endpoint: endpoint, params: params }); },
    apiPost: function(endpoint, body) { return makeRequest("api:post", { endpoint: endpoint, body: body }); }
  };

  send("ready");

  // Auto-resolve ready() if parent doesn't send context within 4 seconds
  setTimeout(function() {
    if (resolveReady) {
      resolveReady({ locale: "zh-CN", i18n: {} });
      resolveReady = null;
    }
  }, 4000);
})();
}


        import { initProactive } from './proactive.js';
        const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;
        for (const [input, output, unit] of [['zoom_factor','zf_val',''], ['max_memory_percent','mmp_val','%'], ['screenshot_quality','sq_val','']]) {
            const slider = document.getElementById(input);
            slider.addEventListener('input', () => { document.getElementById(output).textContent = slider.value + unit; });
        }
        if (bridge) await bridge.ready();
        if (!bridge) console.warn("AstrBotPluginPage bridge not detected, API calls will fail");

        // HTML 转义。
        // ⚠️ 必须同时转义引号：本函数也被用在**属性上下文**
        //    （如 data-xxx="' + escapeHtml(v) + '"）。
        //    旧实现用 textNode → innerHTML 序列化，只转 & < >，
        //    不转 " 与 ' —— 只要 v 里带双引号就能突破属性、注入事件处理器。
        function escapeHtml(text) {
            const s = text == null ? '' : String(text);
            return s.replace(/&/g, '&amp;')
                    .replace(/</g, '&lt;')
                    .replace(/>/g, '&gt;')
                    .replace(/"/g, '&quot;')
                    .replace(/'/g, '&#39;');
        }

        function showBridgeError(msg) {
            const el = document.getElementById('bridgeStatus');
            if (!el) return;
            el.textContent = msg;
            el.className = 'status show error bridge-error';
            el.style.display = 'block';
        }

        const val = id => { const el = document.getElementById(id); return el ? el.value : ''; };
        const checked = id => { const el = document.getElementById(id); return el ? el.checked : false; };
        const num = (id, fb) => { const n = parseInt(val(id), 10); return isNaN(n) ? fb : n; };

        // ==================== 确认弹窗 ====================
        // 插件页面运行在 iframe 中，原生 confirm() 会被沙箱拦截（静默返回 false），
        // 造成"点删除没反应"。这里用自带弹窗替代，返回 Promise<boolean>。
        const confirmMask = document.getElementById('confirmMask');
        const confirmTitle = document.getElementById('confirmTitle');
        const confirmBody = document.getElementById('confirmBody');
        const confirmOkBtn = document.getElementById('confirmOk');
        const confirmCancelBtn = document.getElementById('confirmCancel');
        let _confirmResolve = null;

        function askConfirm(message, opts) {
            const o = opts || {};
            confirmTitle.textContent = o.title || '确认操作';
            confirmBody.innerHTML = message;   // 调用方自行保证内容安全
            confirmOkBtn.textContent = o.okText || '确定';
            confirmOkBtn.className = 'btn ' + (o.danger === false ? '' : 'btn-danger');
            confirmMask.classList.add('show');
            return new Promise(resolve => { _confirmResolve = resolve; });
        }

        function closeConfirm(result) {
            confirmMask.classList.remove('show');
            if (_confirmResolve) { _confirmResolve(result); _confirmResolve = null; }
        }

        confirmOkBtn.addEventListener('click', () => closeConfirm(true));
        confirmCancelBtn.addEventListener('click', () => closeConfirm(false));
        confirmMask.addEventListener('click', e => { if (e.target === confirmMask) closeConfirm(false); });
        document.addEventListener('keydown', e => {
            if (e.key === 'Escape' && confirmMask.classList.contains('show')) closeConfirm(false);
        });

        // ==================== 导航 ====================
        const PAGE_TITLES = {
            config: '配置', capability: '能力控制', workspace: '文件管理',
            takeover: '浏览器接管', memory: '记忆管理', schedule: '定时消息',
            proactive: '主动消息', permission: '权限控制',
            adapter: '工具适配器', adapterperm: '适配器权限控制',
            keywords: '补充工具搜索词', notes: '工具返回文案',
            custom: '自定义工具'
        };

        const proactive = initProactive(bridge, (message, options) => askConfirm(escapeHtml(message), options));
        function revealActiveTab() {
            document.querySelector('.tab.active')?.scrollIntoView({block: 'nearest', inline: 'center'});
        }
        window.matchMedia('(max-width: 900px)').addEventListener('change', revealActiveTab);
        function switchPage(page) {
            if (page === 'proactive' && !proactive.canOpen()) return;
            document.querySelectorAll('.nav-btn').forEach(b => b.classList.toggle('active', b.dataset.page === page));
            document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b.dataset.page === page));
            revealActiveTab();
            document.querySelectorAll('.content').forEach(c => c.classList.remove('active'));
            const target = document.getElementById(page + 'Page');
            if (target) target.classList.add('active');
            const sub = document.getElementById('topbarSub');
            if (sub) sub.textContent = PAGE_TITLES[page] || '更多 LLM 工具';

            if (page === 'capability') loadCapability();
            if (page === 'workspace') loadFiles();
            if (page === 'takeover') { loadTakeoverStatus(); loadTabs(); loadMemory(); }
            else if (tkPreviewMode || tkActiveFlag) exitTakeover();
            if (page === 'memory') { loadMemoryStats(); loadMemoryFilters(); loadMemories(); }
            if (page === 'schedule') loadSchedules();
            if (page === 'proactive') proactive.refresh();
            else proactive.leave();
            if (page === 'permission') loadPermission();
            if (page === 'adapter') loadAdapter();
            if (page === 'adapterperm') loadAdapterPerm();
            if (page === 'keywords') loadKeywords();
            if (page === 'notes') loadNotes();
            if (page === 'custom') loadCustomTools();

            window.scrollTo({ top: 0, behavior: 'smooth' });
        }

        document.getElementById('nav').addEventListener('click', e => {
            const btn = e.target.closest('.nav-btn');
            if (btn) switchPage(btn.dataset.page);
        });
        document.getElementById('tabbar').addEventListener('click', e => {
            const btn = e.target.closest('.tab');
            if (btn) switchPage(btn.dataset.page);
        });

        // ==================== 配置 ====================
        const configStatus = document.getElementById('configStatus');
        const configLoading = document.getElementById('configLoading');
        const saveConfigBtn = document.getElementById('saveConfigBtn');

        function showConfigStatus(msg, type) {
            configStatus.textContent = msg;
            configStatus.className = `status show ${type}`;
            setTimeout(() => configStatus.classList.remove('show'), 3000);
        }

        function getFormValues() {
            // 敏感字段：留空表示"不修改"，回传掩码让后端保留原值
            const authCodeEl = document.getElementById('email_authorization_code');
            const authCodeVal = authCodeEl.value.trim() === '' ? '***' : authCodeEl.value;
            return {
                email_sender: val('email_sender'),
                email_authorization_code: authCodeVal,
                email_smtp_server: val('email_smtp_server'),
                email_smtp_port: num('email_smtp_port', 465),
                max_memories_per_user: num('max_memories_per_user', 100),
                max_inject_memories: num('max_inject_memories', 5),
                memory_inject_enabled: checked('memory_inject_enabled'),
                // 记忆外部 API：令牌留空表示"不修改"，回传掩码让后端保留原值
                memory_api_enabled: checked('memory_api_enabled'),
                memory_api_host: val('memory_api_host'),
                memory_api_port: num('memory_api_port', 6190),
                memory_api_token: (document.getElementById('memory_api_token').value.trim() === '' ? '***' : document.getElementById('memory_api_token').value),
                ai_voice_default_character: val('ai_voice_default_character'),
                ai_voice_max_text_length: num('ai_voice_max_text_length', 500),
                auto_input_status_enabled: checked('auto_input_status_enabled'),
                auto_input_status_timeout: num('auto_input_status_timeout', 10),
                enable_human_typing: checked('enable_human_typing'),
                typing_idle_threshold: num('typing_idle_threshold', 900),
                typing_initial_delay_min: num('typing_initial_delay_min', 5),
                typing_initial_delay_max: num('typing_initial_delay_max', 15),
                enabled: checked('enabled'),
                group_manage_enabled: checked('group_manage_enabled'),
                kick_enabled: checked('kick_enabled'),
                search_enabled: checked('search_enabled'),
                inject_tool_prompt_enabled: checked('inject_tool_prompt_enabled'),
                inject_group_role_enabled: checked('inject_group_role_enabled'),
                inject_memory_discipline_enabled: checked('inject_memory_discipline_enabled'),
                inject_browser_guide_enabled: checked('inject_browser_guide_enabled'),
                // 浏览器操作展示
                browser_always_show_action: checked('browser_always_show_action'),
                browser_action_overlay_enabled: checked('browser_action_overlay_enabled'),
                browser_action_push_text: checked('browser_action_push_text'),
                // 浏览器接管
                takeover_max_seconds: num('takeover_max_seconds', 120),
                takeover_idle_seconds: num('takeover_idle_seconds', 60),
                takeover_jpeg_quality: num('takeover_jpeg_quality', 70),
                takeover_max_width: num('takeover_max_width', 1280),
                image_output_format: val('image_output_format'),
                browser_render_mode: val('browser_render_mode'),
                llm_screenshot_text_only: checked('llm_screenshot_text_only'),
                screenshot_quality: num('screenshot_quality', 80),
                workspace_enabled: checked('workspace_enabled'),
                workspace_banned_patterns: val('workspace_banned_patterns').split('\n').filter(p => p.trim()),
                flash_transfer_dir: val('flash_transfer_dir') || '/tmp/astrbot_flash',
                // 安全
                ssrf_custom_blocked_ranges: val('ssrf_custom_blocked_ranges').split('\n').filter(p => p.trim()),
                resolve_image_restricted: checked('resolve_image_restricted'),
                run_python_sandbox_enabled: checked('run_python_sandbox_enabled'),
                py_sandbox_unlimited: checked('py_sandbox_unlimited'),
                docker_container_name: val('docker_container_name') || 'napcat',
                // 浏览器引擎
                browser_type: val('browser_type'),
                browser_mode: val('browser_mode'),
                cdp_url: val('cdp_url'),
                default_url: val('default_url'),
                proxy: val('proxy'),
                viewport_size: {
                    width: num('viewport_width', 1280),
                    height: num('viewport_height', 720)
                },
                max_pages: num('max_pages', 3),
                timeout: num('timeout', 30),
                zoom_factor: parseFloat(val('zoom_factor')) || 1.0,
                verify_browser: checked('verify_browser'),
                // 浏览器性能
                max_memory_percent: num('max_memory_percent', 90),
                browser_memory_limit_mb: num('browser_memory_limit_mb', 0),
                idle_timeout: num('idle_timeout', 90),
                monitor_interval: num('monitor_interval', 10),
                // 自定义 Python 函数工具（v5.9.0）
                custom_tools_enabled: checked('custom_tools_enabled'),
                custom_tools_allow_global: checked('custom_tools_allow_global'),
                custom_tools_max_concurrency: num('custom_tools_max_concurrency', 3),
                custom_tools_timeout_max: num('custom_tools_timeout_max', 120),
                custom_tools_webui_admins: val('custom_tools_webui_admins').split('\n').map(s => s.trim()).filter(Boolean),
            };
        }

        let pyUnlimitedPrev = false; // 跟踪保存前的无限沙箱状态，用于开启时二次确认

        async function loadConfig() {
            try {
                configLoading.textContent = '加载中...';
                const res = await bridge.apiGet('get_config');
                if (!res.success) throw new Error(res.error || '加载失败');
                const cfg = res.config;
                if (!cfg || typeof cfg !== 'object') {
                    throw new Error('服务端未返回配置内容');
                }
                Object.entries(cfg).forEach(([key, v]) => {
                    // viewport_size 拆分为 width/height 两个输入框
                    if (key === 'viewport_size' && v && typeof v === 'object') {
                        const w = document.getElementById('viewport_width');
                        const h = document.getElementById('viewport_height');
                        if (w) w.value = v.width || 1280;
                        if (h) h.value = v.height || 720;
                        return;
                    }
                    const el = document.getElementById(key);
                    if (!el || el.closest('#pcForm')) return;
                    if (el.type === 'checkbox') el.checked = v ?? false;
                    else if (Array.isArray(v)) el.value = v.join('\n');
                    else if (v === '***') { el.value = ''; el.placeholder = '已保存（留空则不修改）'; }
                    else el.value = v ?? '';
                    // 同步 range 的联动数字显示
                    if (el.type === 'range') el.dispatchEvent(new Event('input'));
                });
                configLoading.textContent = '';
                pyUnlimitedPrev = checked('py_sandbox_unlimited');
            } catch (e) {
                configLoading.textContent = '';
                showBridgeError('配置加载失败: ' + e.message);
                throw e;
            }
        }

        saveConfigBtn.addEventListener('click', async () => {
            configLoading.textContent = '保存中...';
            saveConfigBtn.disabled = true;
            try {
                const fv = getFormValues();
                // 高危开关：从关到开需要二次确认
                if (fv.py_sandbox_unlimited && !pyUnlimitedPrev) {
                    const ok = await askConfirm(
                        '确定开启「Py 无限沙箱」？开启后 AI 生成的代码将拥有整台服务器（容器 root）权限：可读写任意文件、联网、继承环境变量，群成员可能借 AI 间接触发。单次最长开启 30 分钟，到期自动关闭。建议仅调试时临时开启，用完即关。',
                        { title: '高风险操作确认' });
                    if (!ok) {
                        const el = document.getElementById('py_sandbox_unlimited');
                        if (el) el.checked = false;
                        fv.py_sandbox_unlimited = false;
                    }
                }
                const res = await bridge.apiPost('save_config', { config: fv });
                if (res.success) {
                    showConfigStatus('配置已保存', 'success');
                    await loadConfig();
                } else {
                    showConfigStatus(res.error || '保存失败', 'error');
                }
            } catch (e) {
                showConfigStatus(e.message, 'error');
            } finally {
                configLoading.textContent = '';
                saveConfigBtn.disabled = false;
            }
        });

        // ==================== 文件管理 ====================
        const wsStatus = document.getElementById('wsStatus');
        const wsLoading = document.getElementById('wsLoading');
        const fileList = document.getElementById('fileList');

        function showWsStatus(msg, type) {
            wsStatus.textContent = msg;
            wsStatus.className = `status show ${type}`;
            setTimeout(() => wsStatus.classList.remove('show'), 3000);
        }

        function formatSize(bytes) {
            if (bytes == null) return '';
            if (bytes < 1024) return bytes + ' B';
            if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
            return (bytes / 1024 / 1024).toFixed(2) + ' MB';
        }

        async function loadFiles() {
            wsLoading.textContent = '加载中...';
            try {
                const res = await bridge.apiGet('workspace_files');
                if (!res.success) throw new Error(res.error || '加载失败');
                const files = res.files || [];
                if (files.length === 0) {
                    fileList.innerHTML = '<div class="empty">工作区暂无文件</div>';
                    wsLoading.textContent = '';
                    return;
                }
                fileList.innerHTML = files.map(f => {
                    const fname = typeof f === 'string' ? f : (f.name || '');
                    const size = typeof f === 'object' ? f.size : null;
                    return '<div class="list-item">' +
                        '<div class="info"><strong>' + escapeHtml(fname) + '</strong>' +
                        '<div class="meta">' + escapeHtml(formatSize(size)) + '</div></div>' +
                        '<div class="actions">' +
                        '<button class="btn btn-ghost btn-xs" data-dl="' + escapeHtml(fname) + '">下载</button>' +
                        '<button class="btn btn-danger-ghost btn-xs" data-del="' + escapeHtml(fname) + '">删除</button>' +
                        '</div></div>';
                }).join('');
                fileList.querySelectorAll('[data-dl]').forEach(b => b.addEventListener('click', () => downloadFile(b.dataset.dl)));
                fileList.querySelectorAll('[data-del]').forEach(b => b.addEventListener('click', () => deleteFile(b.dataset.del)));
                wsLoading.textContent = '';
            } catch (e) {
                wsLoading.textContent = '';
                fileList.innerHTML = '<div class="empty">加载失败: ' + escapeHtml(e.message) + '</div>';
            }
        }

        async function downloadFile(filename) {
            try {
                const res = await bridge.apiGet('workspace_file_content',
                                                { filename: filename, download: '1' });
                if (!res.success) throw new Error(res.error || '读取失败');
                let blob;
                if (res.b64) {
                    // 二进制安全：base64 → 原始字节 → Blob，
                    // 图片/压缩包/PDF 等任何类型都不会再损坏
                    const bin = atob(res.b64);
                    const bytes = new Uint8Array(bin.length);
                    if (bin.length > 2 * 1024 * 1024) {
                        // 大文件分块解码并让出主线程，避免长时间阻塞 UI
                        const CHUNK = 1024 * 1024;
                        for (let i = 0; i < bin.length; i += CHUNK) {
                            const end = Math.min(i + CHUNK, bin.length);
                            for (let j = i; j < end; j++) bytes[j] = bin.charCodeAt(j);
                            if (end < bin.length) await new Promise(r => setTimeout(r));
                        }
                    } else {
                        for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
                    }
                    blob = new Blob([bytes], { type: 'application/octet-stream' });
                } else {
                    // 兼容旧响应（纯文本）
                    blob = new Blob([res.content], { type: 'text/plain' });
                }
                const url = URL.createObjectURL(blob);
                const a = document.createElement('a');
                a.href = url; a.download = filename; a.click();
                URL.revokeObjectURL(url);
                showWsStatus('已下载 ' + filename, 'success');
            } catch (e) {
                showWsStatus('下载失败: ' + e.message, 'error');
            }
        }

        async function deleteFile(filename) {
            if (!await askConfirm('确定删除文件 <span class="hl">' + escapeHtml(filename) + '</span>？', { title: '删除文件' })) return;
            try {
                const res = await bridge.apiPost('workspace_delete_file', { filename: filename });
                if (res.success) { showWsStatus('已删除 ' + filename, 'success'); loadFiles(); }
                else showWsStatus(res.error || '删除失败', 'error');
            } catch (e) {
                showWsStatus('删除失败: ' + e.message, 'error');
            }
        }

        document.getElementById('refreshFilesBtn').addEventListener('click', loadFiles);
        document.getElementById('uploadFileBtn').addEventListener('click', () => document.getElementById('fileInput').click());
        document.getElementById('fileInput').addEventListener('change', async (ev) => {
            const file = ev.target.files && ev.target.files[0];
            if (!file) return;
            if (file.size > 20 * 1024 * 1024) {
                showWsStatus('文件过大（>20MB），已取消上传', 'error');
                ev.target.value = '';
                return;
            }
            try {
                wsLoading.textContent = '上传中...';
                const base64 = await new Promise((resolve, reject) => {
                    const reader = new FileReader();
                    reader.onload = () => resolve(reader.result.split(',')[1]);
                    reader.onerror = () => reject(new Error('读取文件失败'));
                    reader.readAsDataURL(file);
                });
                const res = await bridge.apiPost('workspace_upload_file', { filename: file.name, content: base64 });
                if (res.success) { showWsStatus('已上传 ' + file.name, 'success'); loadFiles(); }
                else showWsStatus(res.error || '上传失败', 'error');
            } catch (e) {
                showWsStatus('上传失败: ' + e.message, 'error');
            } finally {
                wsLoading.textContent = '';
                ev.target.value = '';
            }
        });

        // ==================== 能力控制 ====================
        const capStatus = document.getElementById('capStatus');
        const capLoading = document.getElementById('capLoading');
        const capabilityList = document.getElementById('capabilityList');
        const saveCapabilityBtn = document.getElementById('saveCapabilityBtn');

        const TOOL_CATEGORIES = {
            '记忆管理': ['add_memory', 'search_memories', 'update_memory', 'delete_memory', 'get_memory_detail'],
            '消息与定时': ['send_message', 'schedule_message', 'cancel_scheduled_message', 'list_scheduled_messages', 'create_scheduled_command', 'list_scheduled_commands', 'cancel_scheduled_command', 'delete_scheduled_command'],
            'QQ空间': ['publish_qzone'],
            '戳一戳与状态': ['send_poke', 'update_qq_status', 'get_qq_status', 'get_fun_status_list'],
            '撤回与邮件': ['recall_by_reply', 'send_qq_email'],
            '群管理基础': ['get_user_group_role', 'set_essence_msg', 'delete_essence_msg', 'set_group_ban', 'set_group_kick', 'set_group_whole_ban', 'set_group_card', 'send_group_notice', 'delete_group_notice', 'list_group_files', 'delete_group_file', 'get_group_members_info'],
            '群管理增强': ['set_group_admin', 'set_group_name', 'get_group_notice_list', 'upload_group_file', 'create_group_file_folder', 'delete_group_folder', 'get_group_honor_info', 'get_group_at_all_remain', 'set_group_special_title', 'get_group_shut_list', 'get_group_ignore_add_request', 'set_group_add_option', 'send_group_sign'],
            '文件操作': ['set_group_portrait', 'move_group_file', 'rename_group_file', 'trans_group_file'],
            '社交互动': ['send_like', 'get_group_msg_history', 'get_friend_msg_history', 'fetch_custom_face'],
            'AI语音': ['get_ai_characters', 'send_ai_voice'],
            '联系人': ['search_contacts', 'list_contacts'],
            '个人资料': ['set_qq_avatar', 'set_input_status', 'set_qq_profile'],
            '闪传功能': ['create_flash_task', 'get_flash_file_list', 'get_flash_file_url', 'send_flash_msg', 'get_share_link', 'get_fileset_info', 'get_fileset_id', 'download_fileset'],
            '在线文件': ['get_online_file_msg', 'send_online_file', 'send_online_folder', 'receive_online_file', 'refuse_online_file', 'cancel_online_file'],
            '好友管理': ['delete_friend'],
            '工作区': ['run_python_code', 'list_workspace_files', 'read_workspace_file', 'delete_workspace_file', 'fetch_url', 'open_page', 'screenshot_page', 'close_page', 'browser_search', 'browser_visit', 'browser_click', 'browser_double_click', 'browser_right_click', 'browser_long_press', 'browser_drag', 'browser_input_at', 'browser_input', 'browser_hover', 'browser_scroll', 'browser_wait', 'browser_zoom', 'browser_screenshot', 'browser_back', 'browser_forward', 'browser_tabs', 'browser_close_tab', 'browser_close', 'browser_chat', 'browser_favorite_list', 'browser_favorite_add', 'browser_favorite_delete', 'browser_install']
        };

        const TOOL_NAMES = {
            'add_memory': '添加记忆', 'search_memories': '搜索记忆', 'update_memory': '更新记忆', 'delete_memory': '删除记忆', 'get_memory_detail': '记忆详情',
            'send_message': '发送消息', 'schedule_message': '定时消息', 'cancel_scheduled_message': '取消定时消息', 'list_scheduled_messages': '定时消息列表',
            'create_scheduled_command': '创建定时指令', 'list_scheduled_commands': '定时指令列表', 'cancel_scheduled_command': '取消定时指令', 'delete_scheduled_command': '删除定时指令',
            'publish_qzone': '发QQ空间', 'send_poke': '戳一戳', 'update_qq_status': '设置在线状态', 'get_qq_status': '获取在线状态', 'get_fun_status_list': '娱乐状态列表',
            'recall_by_reply': '撤回消息', 'send_qq_email': '发送邮件',
            'get_user_group_role': '查询群身份', 'set_essence_msg': '设置精华', 'delete_essence_msg': '取消精华',
            'set_group_ban': '禁言/解禁', 'set_group_kick': '踢人', 'set_group_whole_ban': '全员禁言', 'set_group_card': '修改群名片',
            'send_group_notice': '发送公告', 'delete_group_notice': '删除公告', 'list_group_files': '群文件列表', 'delete_group_file': '删除群文件', 'get_group_members_info': '群成员列表',
            'set_group_admin': '设置管理员', 'set_group_name': '修改群名', 'get_group_notice_list': '公告列表',
            'upload_group_file': '上传群文件', 'create_group_file_folder': '创建文件夹', 'delete_group_folder': '删除文件夹',
            'get_group_honor_info': '群荣誉', 'get_group_at_all_remain': '@全体次数', 'set_group_special_title': '专属头衔',
            'get_group_shut_list': '禁言列表', 'get_group_ignore_add_request': '忽略列表', 'set_group_add_option': '加群验证', 'send_group_sign': '群签到',
            'set_group_portrait': '设置群头像', 'move_group_file': '移动群文件', 'rename_group_file': '重命名群文件', 'trans_group_file': '传输群文件',
            'send_like': '给用户点赞', 'get_group_msg_history': '群历史消息', 'get_friend_msg_history': '好友历史消息', 'fetch_custom_face': '自定义表情',
            'get_ai_characters': 'AI角色列表', 'send_ai_voice': '发送AI语音',
            'search_contacts': '搜索联系人', 'list_contacts': '列出联系人',
            'set_qq_avatar': '设置头像', 'set_input_status': '输入状态', 'set_qq_profile': '修改资料',
            'create_flash_task': '创建闪传', 'get_flash_file_list': '闪传文件列表', 'get_flash_file_url': '闪传下载链接', 'send_flash_msg': '发送闪传',
            'get_share_link': '分享链接', 'get_fileset_info': '文件集信息', 'get_fileset_id': '文件集ID', 'download_fileset': '下载文件集',
            'get_online_file_msg': '在线文件消息', 'send_online_file': '发送文件', 'send_online_folder': '发送文件夹',
            'receive_online_file': '接收文件', 'refuse_online_file': '拒绝文件', 'cancel_online_file': '取消传输',
            'delete_friend': '删除好友',
            'run_python_code': '执行Python代码', 'list_workspace_files': '工作区文件列表', 'fetch_url': '获取网页内容', 'open_page': '打开网页', 'screenshot_page': '网页截图', 'close_page': '关闭浏览器', 'browser_search': '搜索网页', 'browser_visit': '访问链接', 'browser_click': '点击坐标', 'browser_double_click': '双击坐标', 'browser_right_click': '右键坐标', 'browser_long_press': '长按坐标', 'browser_drag': '拖拽坐标', 'browser_input_at': '点击坐标输入', 'browser_input': '输入文字', 'browser_hover': '悬停坐标', 'browser_scroll': '滚动页面', 'browser_wait': '等待页面', 'browser_zoom': '缩放页面', 'browser_screenshot': '截图', 'browser_back': '返回上一页', 'browser_forward': '下一页', 'browser_tabs': '标签页管理', 'browser_close_tab': '关闭标签页', 'browser_close': '关闭浏览器', 'browser_chat': '发送对话', 'browser_favorite_list': '查看收藏夹', 'browser_favorite_add': '添加收藏', 'browser_favorite_delete': '删除收藏', 'browser_install': '安装浏览器',
            'read_workspace_file': '读取工作区文件', 'delete_workspace_file': '删除工作区文件'
        };

        let capabilityConfig = {};
        let capKeyword = '';

        function showCapStatus(msg, type) {
            capStatus.textContent = msg;
            capStatus.className = `status show ${type}`;
            setTimeout(() => capStatus.classList.remove('show'), 3000);
        }

        async function loadCapability() {
            try {
                capLoading.textContent = '加载中...';
                const res = await bridge.apiGet('get_config');
                if (!res.success) throw new Error(res.error || '加载失败');
                capabilityConfig = res.config || {};
                renderCapabilityList();
                capLoading.textContent = '';
            } catch (e) {
                capLoading.textContent = '';
                showCapStatus('加载失败: ' + e.message, 'error');
            }
        }

        function renderCapabilityList() {
            let html = '';
            const kw = capKeyword.trim().toLowerCase();
            for (const [category, tools] of Object.entries(TOOL_CATEGORIES)) {
                const visible = tools.filter(tool => {
                    if (!kw) return true;
                    const name = TOOL_NAMES[tool] || tool;
                    return tool.toLowerCase().includes(kw) || name.toLowerCase().includes(kw);
                });
                if (!visible.length) continue;
                html += '<div class="cat-head">' + escapeHtml(category) + '</div>';
                for (const tool of visible) {
                    const name = TOOL_NAMES[tool] || tool;
                    const isChecked = capabilityConfig['enable_' + tool] !== false;
                    html += '<label class="tool-item" style="cursor:pointer;">';
                    html += '<span class="label">' + escapeHtml(name) + '</span>';
                    html += '<input type="checkbox" id="enable_' + tool + '" ' + (isChecked ? 'checked' : '') +
                            ' style="width:38px;height:22px;flex-shrink:0;accent-color:var(--primary);" />';
                    html += '</label>';
                }
            }
            capabilityList.innerHTML = html || '<div class="empty" style="grid-column:1/-1">没有匹配的工具</div>';
        }

        document.getElementById('capFilter').addEventListener('input', e => {
            capKeyword = e.target.value;
            renderCapabilityList();
        });
        document.getElementById('capSelectAll').addEventListener('click', () => {
            capabilityList.querySelectorAll('input[type="checkbox"]').forEach(el => el.checked = true);
            showCapStatus('已全部勾选，记得点保存', 'success');
        });
        document.getElementById('capSelectNone').addEventListener('click', () => {
            capabilityList.querySelectorAll('input[type="checkbox"]').forEach(el => el.checked = false);
            showCapStatus('已全部取消，记得点保存', 'success');
        });

        saveCapabilityBtn.addEventListener('click', async () => {
            capLoading.textContent = '保存中...';
            saveCapabilityBtn.disabled = true;
            try {
                const updates = {};
                for (const tools of Object.values(TOOL_CATEGORIES)) {
                    for (const tool of tools) {
                        const el = document.getElementById('enable_' + tool);
                        if (el) updates['enable_' + tool] = el.checked;
                    }
                }
                const res = await bridge.apiPost('save_config', { config: updates });
                if (res.success) {
                    showCapStatus('设置已保存', 'success');
                    Object.assign(capabilityConfig, updates);
                } else {
                    showCapStatus(res.error || '保存失败', 'error');
                }
            } catch (e) {
                showCapStatus(e.message, 'error');
            } finally {
                capLoading.textContent = '';
                saveCapabilityBtn.disabled = false;
            }
        });

        // ==================== 权限控制 ====================
        const permStatus = document.getElementById('permStatus');
        const permLoading = document.getElementById('permLoading');
        const permissionList = document.getElementById('permissionList');
        const savePermBtn = document.getElementById('savePermBtn');
        const privacyStatus = document.getElementById('privacyStatus');
        const privacyLoading = document.getElementById('privacyLoading');
        const savePrivacyBtn = document.getElementById('savePrivacyBtn');
        const privacyMode = document.getElementById('privacyMode');
        const privacyDesc = document.getElementById('privacyDesc');

        const TOOL_CATEGORIES_PERM = {
            '记忆管理': ['add_memory', 'search_memories', 'update_memory', 'delete_memory', 'get_memory_detail'],
            '消息与定时': ['send_message', 'schedule_message', 'cancel_scheduled_message', 'list_scheduled_messages', 'create_scheduled_command', 'list_scheduled_commands', 'cancel_scheduled_command', 'delete_scheduled_command'],
            'QQ空间': ['publish_qzone'],
            '戳一戳与状态': ['send_poke', 'update_qq_status', 'get_qq_status', 'get_fun_status_list'],
            '撤回与邮件': ['recall_by_reply', 'send_qq_email'],
            '群管理基础': ['get_user_group_role', 'set_essence_msg', 'delete_essence_msg', 'set_group_ban', 'set_group_kick', 'set_group_whole_ban', 'set_group_card', 'send_group_notice', 'delete_group_notice', 'list_group_files', 'delete_group_file', 'get_group_members_info'],
            '群管理增强': ['set_group_admin', 'set_group_name', 'get_group_notice_list', 'upload_group_file', 'create_group_file_folder', 'delete_group_folder', 'get_group_honor_info', 'get_group_at_all_remain', 'set_group_special_title', 'get_group_shut_list', 'get_group_ignore_add_request', 'set_group_add_option', 'send_group_sign'],
            '群文件扩展': ['set_group_portrait', 'move_group_file', 'rename_group_file', 'trans_group_file'],
            '资料与互动': ['send_like', 'get_group_msg_history', 'get_friend_msg_history', 'fetch_custom_face', 'set_qq_avatar', 'set_input_status', 'set_qq_profile'],
            'AI语音': ['get_ai_characters', 'send_ai_voice'],
            '联系人': ['search_contacts', 'list_contacts'],
            '闪传': ['create_flash_task', 'get_flash_file_list', 'get_flash_file_url', 'send_flash_msg', 'get_share_link', 'get_fileset_info', 'get_fileset_id', 'download_fileset'],
            '在线文件': ['get_online_file_msg', 'send_online_file', 'send_online_folder', 'receive_online_file', 'refuse_online_file', 'cancel_online_file'],
            '好友管理': ['delete_friend'],
            '工作区': ['run_python_code', 'list_workspace_files', 'read_workspace_file', 'delete_workspace_file'],
            '浏览器': ['fetch_url', 'open_page', 'screenshot_page', 'close_page', 'browser_search', 'browser_visit', 'browser_click', 'browser_double_click', 'browser_right_click', 'browser_long_press', 'browser_drag', 'browser_input_at', 'browser_input', 'browser_hover', 'browser_scroll', 'browser_wait', 'browser_zoom', 'browser_screenshot', 'browser_back', 'browser_forward', 'browser_tabs', 'browser_close_tab', 'browser_close', 'browser_chat', 'browser_favorite_list', 'browser_favorite_add', 'browser_favorite_delete', 'browser_install']
        };

        const PERM_LABELS = {
            global: '🌐 全局',
            groupadmin: '👥 群主/管理员',
            admin: '🛡️ 超管',
            disabled: '🚫 禁用'
        };

        let permConfig = {};
        let permKeyword = '';

        function showPermStatus(msg, type) {
            permStatus.textContent = msg;
            permStatus.className = `status show ${type}`;
            setTimeout(() => permStatus.classList.remove('show'), 3000);
        }

        function showPrivacyStatus(msg, type) {
            privacyStatus.textContent = msg;
            privacyStatus.className = `status show ${type}`;
            setTimeout(() => privacyStatus.classList.remove('show'), 3000);
        }

        function updatePrivacyDesc() {
            const mode = privacyMode.value;
            if (mode === 'privacy') {
                privacyDesc.style.background = 'var(--danger-soft)';
                privacyDesc.style.border = '1px solid rgba(216,87,79,0.22)';
                privacyDesc.innerHTML = '<strong style="color:#a83b34;">🔒 隐私模式已开启</strong><br>' +
                    '• LLM 无法看到群号，只能看到群名字<br>' +
                    '• LLM 无法看到用户 QQ 号，只能看到昵称<br>' +
                    '• 聊天记录中的发送者 QQ 号将被替换为 [用户]<br>' +
                    '• 群成员列表中将隐藏 QQ 号<br>' +
                    '<span style="font-size:11.5px;color:var(--text-3);">提示：LLM 仍可通过群名字间接查询群聊记录</span>';
            } else {
                privacyDesc.style.background = 'var(--success-soft)';
                privacyDesc.style.border = '1px solid rgba(30,158,106,0.22)';
                privacyDesc.innerHTML = '<strong style="color:#16764f;">🌐 普通模式</strong><br>' +
                    '• LLM 可以看到群号、QQ号等所有信息<br>' +
                    '• 所有聊天数据对 LLM 完全可见';
            }
        }

        // ==================== 工具适配器 ====================
        let adapterItems = [];
        let adapterKeyword = '';
        let adapterPermConfig = {};
        let adapterPermItems = [];
        let adapterPermKeyword = '';

        function showAdapterStatus(msg, type) {
            const el = document.getElementById('adapterStatus');
            el.textContent = msg;
            el.className = `status show ${type}`;
            setTimeout(() => el.classList.remove('show'), 3000);
        }
        function showAdapterPermStatus(msg, type) {
            const el = document.getElementById('adapterPermStatus');
            el.textContent = msg;
            el.className = `status show ${type}`;
            setTimeout(() => el.classList.remove('show'), 3000);
        }

        function adapterUpdateStat() {
            const total = adapterItems.length;
            const sel = adapterItems.filter(i => i.selected).length;
            const reg = adapterItems.filter(i => i.registered).length;
            const el = document.getElementById('adapterStat');
            if (el) el.textContent = `共 ${total} 个命令 · 已勾选 ${sel} · 已注册 ${reg}`;
        }

        async function loadAdapter() {
            const loading = document.getElementById('adapterLoading');
            try {
                loading.textContent = '枚举中...';
                const res = await bridge.apiGet('adapter_list');
                if (!res.success) throw new Error(res.error || '加载失败');
                adapterItems = res.items || [];
                renderAdapterList();
                adapterUpdateStat();
                loading.textContent = '';
            } catch (e) {
                adapterItems = [];
                renderAdapterList();
                loading.textContent = '';
                showAdapterStatus('加载失败: ' + e.message, 'error');
            }
        }

        function renderAdapterList() {
            const list = document.getElementById('adapterList');
            const kw = adapterKeyword.trim().toLowerCase();
            // 按来源插件分组，组内按命令名排序
            const groups = {};
            for (const it of adapterItems) {
                if (kw && !(it.command.toLowerCase().includes(kw) ||
                            it.plugin.toLowerCase().includes(kw) ||
                            (it.desc || '').toLowerCase().includes(kw) ||
                            it.tool_name.toLowerCase().includes(kw))) continue;
                (groups[it.plugin] = groups[it.plugin] || []).push(it);
            }
            let html = '';
            for (const plugin of Object.keys(groups).sort()) {
                html += '<div class="cat-head">' + escapeHtml(plugin) + '（' + groups[plugin].length + '）</div>';
                for (const it of groups[plugin].sort((a, b) => a.command.localeCompare(b.command))) {
                    const badges = [];
                    if (it.registered) badges.push('<span class="adp-badge ok">已注册</span>');
                    else if (it.selected) badges.push('<span class="adp-badge warn">源命令缺失</span>');
                    if (it.perm_default === 'admin') badges.push('<span class="adp-badge warn">超管</span>');
                    if (it.params_mode === 'typed') badges.push('<span class="adp-badge">带参指令</span>');
                    html += '<div class="tool-item adp-item">';
                    html += '<div class="adp-row">';
                    html += '<input type="checkbox" id="adpsel_' + escapeHtml(it.tool_name) + '"' + (it.selected ? ' checked' : '') + ' />';
                    html += '<span class="adp-name" title="/' + escapeHtml(it.complete_names.join(' /')) + '">/' + escapeHtml(it.command) + '</span>';
                    html += badges.join('');
                    html += '</div>';
                    if (it.desc) html += '<div class="adp-desc">' + escapeHtml(it.desc) + '</div>';
                    html += '<div class="adp-toolname">' + escapeHtml(it.tool_name) + '</div>';
                    html += '</div>';
                }
            }
            list.innerHTML = html || '<div class="empty" style="grid-column:1/-1">没有可桥接的命令（试试「刷新枚举」）</div>';
            // 勾选状态即时同步到内存，保存时统一提交
            for (const it of adapterItems) {
                const cb = document.getElementById('adpsel_' + it.tool_name);
                if (cb) cb.addEventListener('change', () => { it.selected = cb.checked; adapterUpdateStat(); });
            }
        }

        document.getElementById('adapterFilter').addEventListener('input', e => {
            adapterKeyword = e.target.value;
            renderAdapterList();
        });
        document.getElementById('adapterRefreshBtn').addEventListener('click', loadAdapter);

        document.getElementById('adapterSaveBtn').addEventListener('click', async () => {
            const loading = document.getElementById('adapterLoading');
            const btn = document.getElementById('adapterSaveBtn');
            loading.textContent = '保存中...';
            btn.disabled = true;
            try {
                const selected = adapterItems.filter(i => i.selected).map(i => i.tool_name);
                const res = await bridge.apiPost('adapter_save', { selected });
                if (!res.success) throw new Error(res.error || '保存失败');
                showAdapterStatus(`已保存：勾选 ${res.selected_count} 个，实际注册 ${res.registered_count} 个` +
                    (res.skipped ? `（跳过 ${res.skipped} 个无效项）` : ''), 'success');
                await loadAdapter();
            } catch (e) {
                showAdapterStatus(e.message, 'error');
            } finally {
                loading.textContent = '';
                btn.disabled = false;
            }
        });

        // ==================== 适配器权限控制 ====================
        async function loadAdapterPerm() {
            const loading = document.getElementById('adapterPermLoading');
            try {
                loading.textContent = '加载中...';
                const [listRes, cfgRes] = await Promise.all([
                    bridge.apiGet('adapter_list'),
                    bridge.apiGet('get_config')
                ]);
                if (!listRes.success) throw new Error(listRes.error || '枚举失败');
                if (!cfgRes.success) throw new Error(cfgRes.error || '配置加载失败');
                adapterPermItems = (listRes.items || []).filter(i => i.registered);
                adapterPermConfig = cfgRes.config || {};
                renderAdapterPermList();
                loading.textContent = '';
            } catch (e) {
                adapterPermItems = [];
                renderAdapterPermList();
                loading.textContent = '';
                showAdapterPermStatus('加载失败: ' + e.message, 'error');
            }
        }

        function renderAdapterPermList() {
            const list = document.getElementById('adapterPermList');
            const kw = adapterPermKeyword.trim().toLowerCase();
            const visible = adapterPermItems.filter(i => {
                if (!kw) return true;
                return i.tool_name.toLowerCase().includes(kw) ||
                       i.command.toLowerCase().includes(kw) ||
                       i.plugin.toLowerCase().includes(kw) ||
                       (i.desc || '').toLowerCase().includes(kw);
            });
            let html = '';
            for (const it of visible) {
                // 展示"生效档位"（含超管默认档回退），保存时以显式选择覆盖
                const perm = it.perm_effective || 'global';
                // 源命令带 ADMIN 装饰器的高危工具：后端有硬下限，前端锁死为超管档
                const locked = it.perm_default === 'admin';
                html += '<div class="tool-item adp-perm-item">';
                html += '<div class="adp-perm-info">';
                html += '<span class="adp-perm-name" title="' + escapeHtml(it.tool_name) + '">/' + escapeHtml(it.command) + '</span>';
                html += '<span class="adp-perm-plugin">' + escapeHtml(it.plugin) + '</span>';
                if (locked) html += '<span class="adp-badge warn" title="源命令要求 AstrBot 管理员，权限不可下调">超管锁定</span>';
                html += '</div>';
                html += '<select id="adpperm_' + escapeHtml(it.tool_name) + '" class="adp-perm-select"' + (locked ? ' disabled' : '') + '>';
                for (const [lv, lb] of Object.entries(PERM_LABELS)) {
                    html += '<option value="' + lv + '"' + (perm === lv ? ' selected' : '') + '>' + lb + '</option>';
                }
                html += '</select></div>';
            }
            list.innerHTML = html || '<div class="empty" style="grid-column:1/-1">还没有已启用的适配器工具（先到「工具适配器」勾选）</div>';
        }

        document.getElementById('adapterPermFilter').addEventListener('input', e => {
            adapterPermKeyword = e.target.value;
            renderAdapterPermList();
        });

        document.getElementById('adapterPermSaveBtn').addEventListener('click', async () => {
            const loading = document.getElementById('adapterPermLoading');
            const btn = document.getElementById('adapterPermSaveBtn');
            loading.textContent = '保存中...';
            btn.disabled = true;
            try {
                // 与既有权限表合并提交，避免覆盖 109 个自有工具的设置
                const permissions = Object.assign({}, adapterPermConfig.tool_permissions || {});
                for (const it of adapterPermItems) {
                    // 超管锁定的工具（源命令要求 ADMIN）不提交，后端有硬下限
                    if (it.perm_default === 'admin') continue;
                    const el = document.getElementById('adpperm_' + it.tool_name);
                    if (el) permissions[it.tool_name] = el.value;
                }
                const res = await bridge.apiPost('save_config', { config: { tool_permissions: permissions } });
                if (!res.success) throw new Error(res.error || '保存失败');
                adapterPermConfig.tool_permissions = permissions;
                showAdapterPermStatus('适配器权限已保存', 'success');
                await loadAdapterPerm();
            } catch (e) {
                showAdapterPermStatus(e.message, 'error');
            } finally {
                loading.textContent = '';
                btn.disabled = false;
            }
        });

        // ==================== 补充工具搜索词 ====================
        let kwItems = [];
        let kwKeyword = '';
        let kwGroupFilter = 'all';

        function showKwStatus(msg, type) {
            const el = document.getElementById('kwStatus');
            el.textContent = msg;
            el.className = `status show ${type}`;
            setTimeout(() => el.classList.remove('show'), 3000);
        }

        function kwUpdateStat() {
            const el = document.getElementById('kwStat');
            if (!el) return;
            const total = kwItems.length;
            const withExtra = kwItems.filter(i => (i.extra_keywords || []).length).length;
            const extraTotal = kwItems.reduce((n, i) => n + (i.extra_keywords || []).length, 0);
            el.textContent = `共 ${total} 个工具 · ${withExtra} 个有补充词（${extraTotal} 条）`;
        }

        async function loadKeywords() {
            try {
                const res = await bridge.apiGet('tool_keywords');
                if (!res.success) throw new Error(res.error || '加载失败');
                kwItems = res.items || [];
                renderKwList();
                kwUpdateStat();
                kwSetDirty(false);   // 刚加载 = 无未保存改动
            } catch (e) {
                kwItems = [];
                renderKwList();
                kwSetDirty(false);
                showKwStatus('加载失败: ' + e.message, 'error');
            }
        }

        let kwDirty = false;          // 是否有未保存的改动

        // 悬浮保存按钮由「搜索词」页与「返回文案」页共用，按两边的脏标记统一显隐
        function updateFloatingSave() {
            const btn = document.getElementById('floatingSaveBtn');
            const txt = document.getElementById('floatingSaveText');
            const dirty = kwDirty || ntDirty;
            if (btn) btn.classList.toggle('show', dirty);
            if (txt) txt.textContent = (ntDirty && !kwDirty) ? '保存返回文案' : '保存补充词';
        }

        function kwSetDirty(v) {
            kwDirty = !!v;
            updateFloatingSave();
        }

        function kwRenderChips(it) {
            const extras = it.extra_keywords || [];
            const builtin = it.builtin_keywords || [];
            let h = '<div class="kw-section"><div class="kw-section-title">内置搜索词 ' +
                '<span class="kw-hint">（插件维护，不可删除）</span></div><div class="kw-chips">';
            if (builtin.length) {
                h += builtin.map(k => '<span class="kw-chip locked">' + escapeHtml(k) + '</span>').join('');
            } else {
                h += '<span class="kw-empty-tip">（无）</span>';
            }
            h += '</div></div>';

            h += '<div class="kw-section"><div class="kw-section-title">我的补充词 ' +
                '<span class="kw-hint">（' + extras.length + ' 个，可删除）</span></div><div class="kw-chips" data-chips="' +
                escapeHtml(it.tool_name) + '">';
            if (extras.length) {
                h += extras.map((k, i) =>
                    '<span class="kw-chip mine">' + escapeHtml(k) +
                    '<button class="kw-del" data-del="' + escapeHtml(it.tool_name) + '" data-idx="' + i +
                    '" title="删除这个词" aria-label="删除">×</button></span>').join('');
            } else {
                h += '<span class="kw-empty-tip">还没有补充词，在下面添加</span>';
            }
            h += '</div></div>';

            h += '<div class="kw-add-row">' +
                '<input type="text" data-add-input="' + escapeHtml(it.tool_name) +
                '" placeholder="输入一个搜索词后回车，或点「添加」" spellcheck="false" maxlength="40" />' +
                '<button class="btn btn-ghost btn-sm" data-add="' + escapeHtml(it.tool_name) + '">添加</button>' +
                '</div>';
            return h;
        }

        function renderKwList() {
            const list = document.getElementById('kwList');
            const kw = kwKeyword.trim().toLowerCase();
            const visible = kwItems.filter(it => {
                const extras = it.extra_keywords || [];
                if (kwGroupFilter === 'command' && !it.is_command) return false;
                if (kwGroupFilter === 'builtin' && it.is_command) return false;
                if (kwGroupFilter === 'has_extra' && !extras.length) return false;
                if (!kw) return true;
                if (it.tool_name.toLowerCase().includes(kw)) return true;
                if ((it.description || '').toLowerCase().includes(kw)) return true;
                if ((it.builtin_keywords || []).some(k => k.toLowerCase().includes(kw))) return true;
                if (extras.some(k => k.toLowerCase().includes(kw))) return true;
                return false;
            });
            if (!visible.length) {
                list.innerHTML = '<div class="empty" style="grid-column:1/-1">没有匹配的工具</div>';
                return;
            }
            let html = '';
            for (const it of visible) {
                const extras = it.extra_keywords || [];
                html += '<div class="tool-item kw-item" data-item="' + escapeHtml(it.tool_name) + '">';
                html += '<div class="kw-head">';
                html += '<span class="kw-name" title="' + escapeHtml(it.tool_name) + '">' + escapeHtml(it.tool_name) + '</span>';
                if (it.is_command) html += '<span class="adp-badge">适配器</span>';
                if (extras.length) html += '<span class="adp-badge ok">+' + extras.length + '</span>';
                html += '</div>';
                html += '<div class="kw-body">' + kwRenderChips(it) + '</div>';
                html += '</div>';
            }
            list.innerHTML = html;
        }

        // 只重绘单个工具的词条区（避免整页重绘导致输入框失焦）
        function kwRerenderItem(toolName) {
            const it = kwItems.find(x => x.tool_name === toolName);
            const body = document.querySelector('[data-item="' + CSS.escape(toolName) + '"] .kw-body');
            if (it && body) body.innerHTML = kwRenderChips(it);
        }

        // 添加一个补充词
        function kwAddWord(toolName, word) {
            const it = kwItems.find(x => x.tool_name === toolName);
            if (!it) return;
            const w = String(word || '').trim();
            if (!w) return;
            const extras = it.extra_keywords = it.extra_keywords || [];
            const exists = extras.some(k => k.toLowerCase() === w.toLowerCase()) ||
                           (it.builtin_keywords || []).some(k => k.toLowerCase() === w.toLowerCase());
            if (exists) {
                showKwStatus('「' + w + '」已存在，未重复添加', 'error');
                return;
            }
            if (extras.length >= 100) {
                showKwStatus('单个工具最多 100 个补充词', 'error');
                return;
            }
            extras.push(w);
            kwSetDirty(true);
            kwRerenderItem(toolName);
            kwUpdateStat();
        }

        // 删除一个补充词（仅补充词可删，内置词无删除按钮）
        function kwDelWord(toolName, idx) {
            const it = kwItems.find(x => x.tool_name === toolName);
            if (!it || !it.extra_keywords) return;
            if (idx < 0 || idx >= it.extra_keywords.length) return;
            it.extra_keywords.splice(idx, 1);
            kwSetDirty(true);
            kwRerenderItem(toolName);
            kwUpdateStat();
        }

        // 事件委托：删除 / 添加 / 回车
        document.getElementById('kwList').addEventListener('click', e => {
            const del = e.target.closest('[data-del]');
            if (del) {
                kwDelWord(del.dataset.del, parseInt(del.dataset.idx, 10));
                return;
            }
            const add = e.target.closest('[data-add]');
            if (add) {
                const tn = add.dataset.add;
                const input = document.querySelector('[data-add-input="' + CSS.escape(tn) + '"]');
                if (input) { kwAddWord(tn, input.value); input.value = ''; input.focus(); }
            }
        });
        document.getElementById('kwList').addEventListener('keydown', e => {
            const inp = e.target.closest('[data-add-input]');
            if (!inp) return;
            if (e.key === 'Enter') {
                e.preventDefault();
                kwAddWord(inp.dataset.addInput, inp.value);
                inp.value = '';
            }
        });

        document.getElementById('kwFilter').addEventListener('input', e => {
            kwKeyword = e.target.value;
            renderKwList();
        });
        document.getElementById('kwGroup').addEventListener('change', e => {
            kwGroupFilter = e.target.value;
            renderKwList();
        });

        // 悬浮保存按钮（改动后出现在右下角，避免忘记保存）
        // 搜索词页与返回文案页共用，按当前激活页派发
        document.getElementById('floatingSaveBtn').addEventListener('click', async () => {
            const isNotes = document.getElementById('notesPage').classList.contains('active');
            if (isNotes) await ntSave(); else await kwSave();
        });

        async function kwSave() {
            const btn = document.getElementById('floatingSaveBtn');
            const txt = document.getElementById('floatingSaveText');
            btn.disabled = true;
            txt.textContent = '保存中...';
            try {
                // 提交全部工具的当前补充词（后端增量合并，未改动项是等值写入）
                const payload = {};
                for (const it of kwItems) {
                    payload[it.tool_name] = it.extra_keywords || [];
                }
                const res = await bridge.apiPost('tool_keywords_save', { keywords: payload });
                if (!res.success) throw new Error(res.error || '保存失败');
                kwSetDirty(false);
                txt.textContent = '已保存';
                showKwStatus(`已保存：${res.saved} 个工具有补充词，清除 ${res.cleared} 个`, 'success');
                await loadKeywords();
                setTimeout(() => { txt.textContent = '保存补充词'; }, 1600);
            } catch (e) {
                txt.textContent = '保存失败，点击重试';
                showKwStatus(e.message, 'error');
            } finally {
                btn.disabled = false;
            }
        }

        // ==================== 工具返回文案 ====================
        let ntItems = [];
        let ntKeyword = '';
        let ntGroupFilter = 'all';
        let ntDirty = false;

        const NT_VARS = ['{tool}', '{status}', '{result}'];

        function showNtStatus(msg, type) {
            const el = document.getElementById('ntStatus');
            el.textContent = msg;
            el.className = `status show ${type}`;
            setTimeout(() => el.classList.remove('show'), 3000);
        }

        function ntSetDirty(v) {
            ntDirty = !!v;
            updateFloatingSave();
        }

        function ntUpdateStat() {
            const el = document.getElementById('ntStat');
            if (!el) return;
            const withNote = ntItems.filter(i => (i.note || '').trim()).length;
            el.textContent = `共 ${ntItems.length} 个工具 · ${withNote} 个有文案`;
        }

        async function loadNotes() {
            try {
                const res = await bridge.apiGet('tool_notes');
                if (!res.success) throw new Error(res.error || '加载失败');
                ntItems = res.items || [];
                renderNtList();
                ntUpdateStat();
                ntSetDirty(false);   // 刚加载 = 无未保存改动
            } catch (e) {
                ntItems = [];
                renderNtList();
                ntSetDirty(false);
                showNtStatus('加载失败: ' + e.message, 'error');
            }
        }

        function ntRenderEditor(it) {
            let h = '<div class="nt-edit">';
            h += '<textarea data-nt-input="' + escapeHtml(it.tool_name) + '" maxlength="1000" ' +
                 'placeholder="给这个工具写一段补充说明；留空表示不追加">' +
                 escapeHtml(it.note || '') + '</textarea>';
            h += '<div class="nt-vars">';
            h += NT_VARS.map(v => '<button type="button" class="nt-var" data-nt-var="' + v +
                 '" data-nt-target="' + escapeHtml(it.tool_name) + '">' + v + '</button>').join('');
            h += '</div></div>';
            return h;
        }

        function renderNtList() {
            const list = document.getElementById('ntList');
            const kw = ntKeyword.trim().toLowerCase();
            const visible = ntItems.filter(it => {
                const note = (it.note || '').trim();
                if (ntGroupFilter === 'command' && !it.is_command) return false;
                if (ntGroupFilter === 'builtin' && it.is_command) return false;
                if (ntGroupFilter === 'has_note' && !note) return false;
                if (!kw) return true;
                if (it.tool_name.toLowerCase().includes(kw)) return true;
                if ((it.description || '').toLowerCase().includes(kw)) return true;
                if (note.toLowerCase().includes(kw)) return true;
                return false;
            });
            if (!visible.length) {
                list.innerHTML = '<div class="empty" style="grid-column:1/-1">没有匹配的工具</div>';
                return;
            }
            let html = '';
            for (const it of visible) {
                const note = (it.note || '').trim();
                html += '<div class="tool-item nt-item" data-nt-item="' + escapeHtml(it.tool_name) + '">';
                html += '<div class="nt-head">';
                html += '<span class="nt-name" title="' + escapeHtml(it.tool_name) + '">' +
                        escapeHtml(it.tool_name) + '</span>';
                if (it.is_command) html += '<span class="adp-badge">适配器</span>';
                if (note) html += '<span class="adp-badge ok">已设置</span>';
                html += '</div>';
                if (it.description) html += '<div class="nt-desc">' + escapeHtml(it.description) + '</div>';
                html += ntRenderEditor(it);
                html += '</div>';
            }
            list.innerHTML = html;
        }

        // 输入即记到内存，改动后浮出保存按钮
        document.getElementById('ntList').addEventListener('input', e => {
            const ta = e.target.closest('[data-nt-input]');
            if (!ta) return;
            const it = ntItems.find(x => x.tool_name === ta.dataset.ntInput);
            if (!it) return;
            it.note = ta.value;
            ntSetDirty(true);
        });
        // 点击变量按钮：在光标处插入变量名
        document.getElementById('ntList').addEventListener('click', e => {
            const vb = e.target.closest('[data-nt-var]');
            if (!vb) return;
            e.preventDefault();
            const tn = vb.dataset.ntTarget;
            const it = ntItems.find(x => x.tool_name === tn);
            const ta = document.querySelector('[data-nt-input="' + CSS.escape(tn) + '"]');
            if (!it || !ta) return;
            const v = vb.dataset.ntVar;
            const start = ta.selectionStart == null ? ta.value.length : ta.selectionStart;
            const end = ta.selectionEnd == null ? ta.value.length : ta.selectionEnd;
            ta.value = ta.value.slice(0, start) + v + ta.value.slice(end);
            it.note = ta.value;
            ta.focus();
            const pos = start + v.length;
            try { ta.setSelectionRange(pos, pos); } catch (_) {}
            ntSetDirty(true);
        });
        document.getElementById('ntFilter').addEventListener('input', e => {
            ntKeyword = e.target.value;
            renderNtList();
        });
        document.getElementById('ntGroup').addEventListener('change', e => {
            ntGroupFilter = e.target.value;
            renderNtList();
        });

        async function ntSave() {
            const btn = document.getElementById('floatingSaveBtn');
            const txt = document.getElementById('floatingSaveText');
            btn.disabled = true;
            txt.textContent = '保存中...';
            try {
                const payload = {};
                for (const it of ntItems) payload[it.tool_name] = it.note || '';
                const res = await bridge.apiPost('tool_notes_save', { notes: payload });
                if (!res.success) throw new Error(res.error || '保存失败');
                ntSetDirty(false);
                txt.textContent = '已保存';
                showNtStatus(`已保存：${res.saved} 个工具有文案，清除 ${res.cleared} 个`, 'success');
                await loadNotes();
                setTimeout(() => { txt.textContent = '保存返回文案'; }, 1600);
            } catch (e) {
                txt.textContent = '保存失败，点击重试';
                showNtStatus(e.message, 'error');
            } finally {
                btn.disabled = false;
            }
        }

        async function loadPermission() {
            try {
                permLoading.textContent = '加载中...';
                const res = await bridge.apiGet('get_config');
                if (!res.success) throw new Error(res.error || '加载失败');
                permConfig = res.config || {};
                renderPermissionList();
                privacyMode.value = permConfig.privacy_mode || 'normal';
                updatePrivacyDesc();
                permLoading.textContent = '';
            } catch (e) {
                permLoading.textContent = '';
                showPermStatus('加载失败: ' + e.message, 'error');
            }
        }

        function renderPermissionList() {
            // 填充批量设置下拉（保留当前选择）
            const batchCat = document.getElementById('batchPermCategory');
            const keep = batchCat.value;
            batchCat.innerHTML = '';
            for (const cat of Object.keys(TOOL_CATEGORIES_PERM)) {
                batchCat.innerHTML += '<option value="' + escapeHtml(cat) + '">' + escapeHtml(cat) + '</option>';
            }
            if (keep) batchCat.value = keep;

            let html = '';
            const kw = permKeyword.trim().toLowerCase();
            for (const [category, tools] of Object.entries(TOOL_CATEGORIES_PERM)) {
                const visible = tools.filter(tool => {
                    if (!kw) return true;
                    const name = TOOL_NAMES[tool] || tool;
                    return tool.toLowerCase().includes(kw) || name.toLowerCase().includes(kw);
                });
                if (!visible.length) continue;
                html += '<div class="cat-head">' + escapeHtml(category) + '</div>';
                for (const tool of visible) {
                    const name = TOOL_NAMES[tool] || tool;
                    const perm = (permConfig.tool_permissions || {})[tool] || 'global';
                    html += '<div class="tool-item">';
                    html += '<span class="label" title="' + escapeHtml(tool) + '">' + escapeHtml(name) + '</span>';
                    html += '<select id="perm_' + tool + '">';
                    for (const [lv, lb] of Object.entries(PERM_LABELS)) {
                        html += '<option value="' + lv + '"' + (perm === lv ? ' selected' : '') + '>' + lb + '</option>';
                    }
                    html += '</select></div>';
                }
            }
            permissionList.innerHTML = html || '<div class="empty" style="grid-column:1/-1">没有匹配的工具</div>';
        }

        document.getElementById('permFilter').addEventListener('input', e => {
            permKeyword = e.target.value;
            renderPermissionList();
        });

        document.getElementById('batchPermBtn').addEventListener('click', () => {
            const cat = document.getElementById('batchPermCategory').value;
            const level = document.getElementById('batchPermLevel').value;
            const tools = TOOL_CATEGORIES_PERM[cat] || [];
            for (const tool of tools) {
                const el = document.getElementById('perm_' + tool);
                if (el) el.value = level;
            }
            const levelName = { global: '🌐 全局', groupadmin: '👥 群主/管理员（仅群聊）', admin: '🛡️ 超管', disabled: '🚫 禁用' }[level] || level;
            showPermStatus('已将「' + cat + '」全部设为 ' + levelName + '，记得点保存', 'success');
        });

        savePermBtn.addEventListener('click', async () => {
            permLoading.textContent = '保存中...';
            savePermBtn.disabled = true;
            try {
                const permissions = {};
                for (const tools of Object.values(TOOL_CATEGORIES_PERM)) {
                    for (const tool of tools) {
                        const el = document.getElementById('perm_' + tool);
                        if (el) permissions[tool] = el.value;
                    }
                }
                const res = await bridge.apiPost('save_config', { config: { tool_permissions: permissions } });
                if (res.success) {
                    showPermStatus('权限设置已保存', 'success');
                    permConfig.tool_permissions = permissions;
                } else {
                    showPermStatus(res.error || '保存失败', 'error');
                }
            } catch (e) {
                showPermStatus(e.message, 'error');
            } finally {
                permLoading.textContent = '';
                savePermBtn.disabled = false;
            }
        });

        savePrivacyBtn.addEventListener('click', async () => {
            privacyLoading.textContent = '保存中...';
            savePrivacyBtn.disabled = true;
            try {
                const res = await bridge.apiPost('save_config', { config: { privacy_mode: privacyMode.value } });
                if (res.success) {
                    showPrivacyStatus('隐私设置已保存', 'success');
                    permConfig.privacy_mode = privacyMode.value;
                } else {
                    showPrivacyStatus(res.error || '保存失败', 'error');
                }
            } catch (e) {
                showPrivacyStatus(e.message, 'error');
            } finally {
                privacyLoading.textContent = '';
                savePrivacyBtn.disabled = false;
            }
        });

        privacyMode.addEventListener('change', updatePrivacyDesc);

        // ==================== 记忆管理 ====================
        const memoryStatus = document.getElementById('memoryStatus');
        let memoryData = [];
        const selectedMemoryIds = new Set();

        function showMemoryStatus(msg, type) {
            memoryStatus.textContent = msg;
            memoryStatus.className = `status show ${type}`;
            setTimeout(() => memoryStatus.classList.remove('show'), 3500);
        }

        function importanceClass(imp) {
            const n = parseInt(imp, 10) || 5;
            if (n >= 8) return 'imp-h';
            if (n >= 4) return 'imp-m';
            return 'imp-l';
        }

        async function loadMemoryStats() {
            try {
                const res = await bridge.apiGet('memory_stats');
                if (!res.success) return;
                const s = res.stats || {};
                document.getElementById('statTotal').textContent = s.total ?? 0;
                document.getElementById('statUsers').textContent = s.user_count ?? 0;
                document.getElementById('statTags').textContent = s.tag_count ?? 0;
                document.getElementById('statHigh').textContent = (s.by_importance || {})['高(8-10)'] ?? 0;
            } catch (e) { /* 统计失败不影响主流程 */ }
        }

        async function loadMemoryFilters() {
            try {
                const [uRes, tRes] = await Promise.all([
                    bridge.apiGet('memory_users'),
                    bridge.apiGet('memory_tags')
                ]);
                const uSel = document.getElementById('memoryUserFilter');
                const tSel = document.getElementById('memoryTagFilter');
                const keepU = uSel.value, keepT = tSel.value;
                if (uRes.success) {
                    uSel.innerHTML = '<option value="">全部用户</option>' +
                        (uRes.users || []).map(u =>
                            '<option value="' + escapeHtml(u.user_id) + '">' +
                            escapeHtml(u.user_id) + ' (' + u.count + ')</option>').join('');
                    if (keepU) uSel.value = keepU;
                }
                if (tRes.success) {
                    tSel.innerHTML = '<option value="">全部标签</option>' +
                        (tRes.tags || []).map(t =>
                            '<option value="' + escapeHtml(t.tag) + '">' +
                            escapeHtml(t.tag) + ' (' + t.count + ')</option>').join('');
                    if (keepT) tSel.value = keepT;
                }
            } catch (e) { /* 忽略 */ }
        }

        function fillMemoryForm(m) {
            document.getElementById('memoryUserId').value = m.user_id || '';
            document.getElementById('memoryContent').value = m.content || '';
            document.getElementById('memoryTags').value = (m.tags || []).join(', ');
            document.getElementById('memoryImportance').value = m.importance || 5;
            document.getElementById('editingMemoryId').value = m.id || '';
            document.getElementById('saveMemoryBtn').textContent = '保存修改';
            document.getElementById('cancelEditMemoryBtn').style.display = '';
            document.getElementById('memoryFormHint').textContent = '正在编辑记忆 ' + (m.id || '') + '，修改后点「保存修改」。';
            document.getElementById('memoryPage').scrollIntoView({ behavior: 'smooth', block: 'start' });
        }

        function resetMemoryForm() {
            document.getElementById('memoryUserId').value = '';
            document.getElementById('memoryContent').value = '';
            document.getElementById('memoryTags').value = '';
            document.getElementById('memoryImportance').value = '5';
            document.getElementById('editingMemoryId').value = '';
            document.getElementById('saveMemoryBtn').textContent = '添加记忆';
            document.getElementById('cancelEditMemoryBtn').style.display = 'none';
            document.getElementById('memoryFormHint').textContent = '填写信息后添加新记忆，或从下方列表选择记忆进行编辑。';
        }

        function updateSelCount() {
            document.getElementById('memSelCount').textContent = selectedMemoryIds.size;
        }

        function renderMemoryList() {
            const container = document.getElementById('memoryList');
            if (!memoryData.length) {
                container.innerHTML = '<div class="empty" style="grid-column:1/-1">没有符合条件的记忆</div>';
                updateSelCount();
                return;
            }
            container.innerHTML = memoryData.map(m => {
                const mid = String(m.id);
                const tags = (m.tags || []).map(t => '<span class="chip">' + escapeHtml(t) + '</span>').join('');
                const imp = parseInt(m.importance, 10) || 5;
                const sel = selectedMemoryIds.has(mid);
                const raw = String(m.content || '');
                const isLong = raw.length > 160;
                return '<div class="mem-card' + (sel ? ' sel' : '') + '" data-id="' + escapeHtml(mid) + '">' +
                    '<input type="checkbox" class="pick" ' + (sel ? 'checked' : '') + ' data-pick="' + escapeHtml(mid) + '" />' +
                    '<div class="body" data-body="' + escapeHtml(mid) + '">' + escapeHtml(raw) + '</div>' +
                    (isLong ? '<button class="btn btn-ghost btn-xs" data-more="' + escapeHtml(mid) + '" ' +
                              'style="margin-top:6px;padding:2px 9px;font-size:11px;">展开全文</button>' : '') +
                    '<div class="tags">' + tags +
                        '<span class="chip ' + importanceClass(imp) + '">重要 ' + imp + '</span>' +
                    '</div>' +
                    '<div class="foot">' +
                        '<span class="uid" title="' + escapeHtml(m.user_id) + '">👤 ' + escapeHtml(m.user_id) + ' · ' + escapeHtml(m.updated_at || '') + '</span>' +
                        '<span class="ops">' +
                            '<button class="btn btn-ghost btn-xs" data-edit="' + escapeHtml(mid) + '">编辑</button>' +
                            '<button class="btn btn-danger-ghost btn-xs" data-del="' + escapeHtml(mid) + '">删除</button>' +
                        '</span>' +
                    '</div>' +
                '</div>';
            }).join('');

            container.querySelectorAll('[data-pick]').forEach(cb => {
                cb.addEventListener('change', () => {
                    const mid = String(cb.dataset.pick);
                    const card = cb.closest('.mem-card');
                    if (cb.checked) { selectedMemoryIds.add(mid); card.classList.add('sel'); }
                    else { selectedMemoryIds.delete(mid); card.classList.remove('sel'); }
                    updateSelCount();
                });
            });
            container.querySelectorAll('[data-more]').forEach(b => {
                b.addEventListener('click', () => {
                    const body = container.querySelector('[data-body="' + b.dataset.more + '"]');
                    if (!body) return;
                    const expanded = body.classList.toggle('expanded');
                    b.textContent = expanded ? '收起' : '展开全文';
                });
            });
            container.querySelectorAll('[data-edit]').forEach(b => {
                b.addEventListener('click', () => {
                    const found = memoryData.find(x => String(x.id) === String(b.dataset.edit));
                    if (found) fillMemoryForm(found);
                });
            });
            container.querySelectorAll('[data-del]').forEach(b => {
                b.addEventListener('click', () => deleteMemory(b.dataset.del));
            });
            updateSelCount();
        }

        async function loadMemories(keyword) {
            const container = document.getElementById('memoryList');
            try {
                const kw = keyword !== undefined ? keyword : document.getElementById('memoryKeyword').value;
                const res = await bridge.apiGet('memories', { keyword: kw || '', limit: 99999 });
                if (!res.success) {
                    container.innerHTML = '<div class="empty">加载失败</div>';
                    return;
                }
                memoryData = res.memories || [];

                // 前端二次筛选（用户 / 标签 / 排序）
                const uf = document.getElementById('memoryUserFilter').value;
                const tf = document.getElementById('memoryTagFilter').value;
                const sortBy = document.getElementById('memorySortBy').value;
                if (uf) memoryData = memoryData.filter(m => String(m.user_id) === uf);
                if (tf) memoryData = memoryData.filter(m => (m.tags || []).includes(tf));
                if (sortBy === 'importance') {
                    memoryData.sort((a, b) => (parseInt(b.importance, 10) || 0) - (parseInt(a.importance, 10) || 0));
                } else {
                    memoryData.sort((a, b) => String(b[sortBy] || '').localeCompare(String(a[sortBy] || '')));
                }

                // 清掉已不在列表中的选中项
                const alive = new Set(memoryData.map(m => String(m.id)));
                for (const id of Array.from(selectedMemoryIds)) {
                    if (!alive.has(id)) selectedMemoryIds.delete(id);
                }
                renderMemoryList();
            } catch (e) {
                container.innerHTML = '<div class="empty">请求错误: ' + escapeHtml(e.message) + '</div>';
            }
        }

        async function deleteMemory(id) {
            if (!await askConfirm('确定删除这条记忆？此操作不可撤销。', { title: '删除记忆' })) return;
            try {
                const res = await bridge.apiPost('delete_memory', { memory_id: id });
                if (res.success) {
                    showMemoryStatus('已删除', 'success');
                    selectedMemoryIds.delete(String(id));
                    loadMemoryStats();
                    loadMemories();
                } else showMemoryStatus(res.error || '删除失败', 'error');
            } catch (e) { showMemoryStatus(e.message, 'error'); }
        }

        document.getElementById('saveMemoryBtn').addEventListener('click', async () => {
            const editingId = document.getElementById('editingMemoryId').value;
            const userId = document.getElementById('memoryUserId').value.trim();
            const content = document.getElementById('memoryContent').value.trim();
            const tagsStr = document.getElementById('memoryTags').value.trim();
            const importance = num('memoryImportance', 5);
            if (!userId || !content) { showMemoryStatus('请填写用户 ID 与内容', 'error'); return; }
            const tags = tagsStr ? tagsStr.split(/[,，]/).map(t => t.trim()).filter(t => t) : [];
            try {
                if (editingId) {
                    const res = await bridge.apiPost('update_memory', { memory_id: editingId, content, tags, importance });
                    if (res.success) { showMemoryStatus('已更新', 'success'); resetMemoryForm(); loadMemories(); loadMemoryStats(); loadMemoryFilters(); }
                    else showMemoryStatus(res.error || '更新失败', 'error');
                } else {
                    const res = await bridge.apiPost('add_memory', { user_id: userId, content, tags, importance });
                    if (res.success) { showMemoryStatus('已添加', 'success'); resetMemoryForm(); loadMemories(); loadMemoryStats(); loadMemoryFilters(); }
                    else showMemoryStatus(res.error || '添加失败', 'error');
                }
            } catch (e) { showMemoryStatus(e.message, 'error'); }
        });

        document.getElementById('cancelEditMemoryBtn').addEventListener('click', () => {
            resetMemoryForm();
            showMemoryStatus('已取消编辑', 'success');
        });

        document.getElementById('searchMemoryBtn').addEventListener('click', () => loadMemories());
        document.getElementById('memoryKeyword').addEventListener('keydown', e => {
            if (e.key === 'Enter') loadMemories();
        });
        ['memoryUserFilter', 'memoryTagFilter', 'memorySortBy'].forEach(id => {
            document.getElementById(id).addEventListener('change', () => loadMemories());
        });

        document.getElementById('memSelectAll').addEventListener('change', e => {
            const on = e.target.checked;
            memoryData.forEach(m => {
                const mid = String(m.id);
                if (on) selectedMemoryIds.add(mid); else selectedMemoryIds.delete(mid);
            });
            renderMemoryList();
        });

        async function memoryBatch(payload, okMsg) {
            if (!selectedMemoryIds.size) { showMemoryStatus('请先勾选要操作的记忆', 'error'); return; }
            try {
                const res = await bridge.apiPost('memory_batch', Object.assign({ memory_ids: Array.from(selectedMemoryIds) }, payload));
                if (res.success) {
                    showMemoryStatus(res.message || okMsg, 'success');
                    if (payload.action === 'delete') selectedMemoryIds.clear();
                    loadMemories(); loadMemoryStats(); loadMemoryFilters();
                } else showMemoryStatus(res.error || '操作失败', 'error');
            } catch (e) { showMemoryStatus(e.message, 'error'); }
        }

        document.getElementById('bulkDeleteBtn').addEventListener('click', async () => {
            if (!selectedMemoryIds.size) { showMemoryStatus('请先勾选要删除的记忆', 'error'); return; }
            const n = selectedMemoryIds.size;
            if (!await askConfirm('确定删除选中的 <span class="hl">' + n + '</span> 条记忆？此操作不可撤销。',
                                  { title: '批量删除记忆' })) return;
            memoryBatch({ action: 'delete' }, '已删除');
        });
        document.getElementById('bulkImportanceBtn').addEventListener('click', () => {
            memoryBatch({ action: 'importance', importance: num('bulkImportance', 8) }, '已调整重要度');
        });
        document.getElementById('bulkTagBtn').addEventListener('click', () => {
            const tag = val('bulkTag').trim();
            if (!tag) { showMemoryStatus('请填写要添加的标签', 'error'); return; }
            memoryBatch({ action: 'tag', tag: tag }, '已添加标签');
        });

        document.getElementById('memExportBtn').addEventListener('click', async () => {
            try {
                const res = await bridge.apiGet('memory_export');
                if (!res.success) throw new Error(res.error || '导出失败');
                const text = JSON.stringify(res.data, null, 2);
                const blob = new Blob([text], { type: 'application/json' });
                const url = URL.createObjectURL(blob);
                const a = document.createElement('a');
                a.href = url;
                a.download = 'qzone_memories_' + new Date().toISOString().slice(0, 10) + '.json';
                a.click();
                URL.revokeObjectURL(url);
                const n = (res.data && res.data.memories || []).length;
                showMemoryStatus('已导出 ' + n + ' 条记忆', 'success');
            } catch (e) { showMemoryStatus(e.message, 'error'); }
        });

        document.getElementById('memImportBtn').addEventListener('click', () => document.getElementById('memImportInput').click());
        document.getElementById('memImportInput').addEventListener('change', async ev => {
            const file = ev.target.files && ev.target.files[0];
            if (!file) return;
            try {
                const text = await file.text();
                const payload = JSON.parse(text);
                const res = await bridge.apiPost('memory_import', { data: payload });
                if (res.success) {
                    showMemoryStatus(res.message || '导入完成', 'success');
                    loadMemories(); loadMemoryStats(); loadMemoryFilters();
                } else showMemoryStatus(res.error || '导入失败', 'error');
            } catch (e) {
                showMemoryStatus('导入失败（请确认是有效的 JSON 备份文件）: ' + e.message, 'error');
            } finally {
                ev.target.value = '';
            }
        });

        document.getElementById('memDedupeBtn').addEventListener('click', async () => {
            const hint = document.getElementById('memDupHint');
            try {
                hint.textContent = '检查中…';
                const chk = await bridge.apiGet('memory_duplicates');
                if (!chk.success) throw new Error(chk.error || '检测失败');
                const removable = chk.removable || 0;
                if (!removable) { hint.textContent = '未发现重复'; showMemoryStatus('没有发现重复记忆', 'success'); return; }
                if (!await askConfirm(
                        '发现 <span class="hl">' + removable + '</span> 条重复记忆（' + chk.groups.length + ' 组），确定清理？<br>' +
                        '<span style="font-size:12px;color:var(--text-3)">每组只保留最早的一条。</span>',
                        { title: '清理重复记忆', okText: '清理' })) {
                    hint.textContent = '发现 ' + removable + ' 条重复（未清理）';
                    return;
                }
                const res = await bridge.apiPost('memory_dedupe', {});
                if (res.success) {
                    hint.textContent = '已清理 ' + (res.removed || 0) + ' 条';
                    showMemoryStatus(res.message || '去重完成', 'success');
                    loadMemories(); loadMemoryStats(); loadMemoryFilters();
                } else showMemoryStatus(res.error || '去重失败', 'error');
            } catch (e) {
                hint.textContent = '';
                showMemoryStatus(e.message, 'error');
            }
        });

        // ==================== 浏览器接管 ====================
        const tkDisabled = document.getElementById('tkDisabled');
        const tkIdle = document.getElementById('tkIdle');
        const tkActive = document.getElementById('tkActive');
        const tkScreen = document.getElementById('tkScreen');
        const tkCursor = document.getElementById('tkCursor');
        const tkOverlay = document.getElementById('tkOverlay');
        const tkOverlayTxt = document.getElementById('tkOverlayTxt');
        const tkReason = document.getElementById('tkReason');
        const tkTimer = document.getElementById('tkTimer');
        const tkMeta = document.getElementById('tkMeta');
        const tkStatus = document.getElementById('tkStatus');
        const tkStage = document.getElementById('tkStage');
        const tkKeyInput = document.getElementById('tkKeyInput');

        let tkSubId = null;          // SSE 订阅 id
        let tkSubGen = 0;            // SSE 订阅代次：退出/重订时递增，使在途订阅落定回调失效
        let lastSubAttempt = 0;      // 最近一次订阅尝试时刻（失败重试节流用）
        let tkActiveFlag = false;    // 是否正处于接管中
        let tkPollTimer = null;      // 状态轮询定时器
        let tkState = null;          // 最近一次服务端状态
        let tkSessionId = null;

        function showTkStatus(msg, type) {
            tkStatus.textContent = msg;
            tkStatus.className = `status show ${type}`;
            setTimeout(() => tkStatus.classList.remove('show'), 3000);
        }

        // ---- 视图切换 ----
        function setTkView(view) {
            tkDisabled.style.display = view === 'disabled' ? '' : 'none';
            tkIdle.style.display = view === 'idle' ? '' : 'none';
            tkActive.style.display = view === 'active' ? '' : 'none';
        }

        // ==================== 内存占用进度条 ====================
        const memSegOther = document.getElementById('memSegOther');
        const memSegBrowser = document.getElementById('memSegBrowser');
        const memMark = document.getElementById('memMark');
        const memSummary = document.getElementById('memSummary');

        function fmtMB(mb) {
            if (mb === null || mb === undefined || isNaN(mb)) return '–';
            if (mb >= 1024) return (mb / 1024).toFixed(2) + ' GB';
            return Math.round(mb) + ' MB';
        }

        function renderMemory(mem) {
            if (!mem) {
                if (memSummary) memSummary.textContent = '暂无内存数据';
                return;
            }
            const total = mem.total || 0;
            if (!total) {
                if (memSummary) memSummary.textContent = '无法读取内存信息';
                return;
            }

            const other = mem.other || 0;
            const browser = mem.browser || 0;
            const pctOther = Math.min(100, other / total * 100);
            const pctBrowser = Math.min(100 - pctOther, browser / total * 100);
            const pctThreshold = mem.threshold
                ? Math.min(100, mem.threshold / total * 100) : 0;

            if (memSegOther) memSegOther.style.width = pctOther.toFixed(2) + '%';
            if (memSegBrowser) {
                memSegBrowser.style.left = pctOther.toFixed(2) + '%';
                memSegBrowser.style.width = pctBrowser.toFixed(2) + '%';
            }
            if (memMark) {
                if (pctThreshold > 0 && pctThreshold < 100) {
                    memMark.style.display = '';
                    memMark.style.left = pctThreshold.toFixed(2) + '%';
                    memMark.setAttribute('data-label',
                        '关闭阈值 ' + mem.limit_percent + '%');
                } else {
                    memMark.style.display = 'none';
                }
            }

            if (memSummary) {
                const state = mem.browser_running ? '浏览器运行中' : '浏览器未启动';
                let extra = '';
                if (mem.browser_running && mem.browser_procs) {
                    extra = ` · 浏览器 ${mem.browser_procs} 个进程`;
                    if (mem.browser_zombies) {
                        extra += `（${mem.browser_zombies} 个僵尸待回收）`;
                    }
                }
                memSummary.textContent =
                    `服务器已用 ${mem.percent}%（${fmtMB(mem.used)} / ${fmtMB(total)}）· ${state}${extra}`;
            }

            const setTxt = (id, v) => {
                const el = document.getElementById(id);
                if (el) el.textContent = v;
            };
            setTxt('memOtherTxt', fmtMB(other));
            setTxt('memBrowserTxt', mem.browser_running ? fmtMB(browser) : '未运行');
            setTxt('memThresholdTxt',
                mem.browser_limit_mb > 0
                    ? fmtMB(mem.browser_limit_mb)
                    : (mem.threshold ? fmtMB(mem.threshold) + ` (${mem.limit_percent}%)` : '未启用'));
            setTxt('memTotalTxt', fmtMB(total));
            setTxt('memUsedTxt', `${mem.percent}%`);
            setTxt('memLimitTxt',
                mem.browser_limit_mb > 0
                    ? `${mem.browser_limit_mb} MB`
                    : (mem.limit_percent ? mem.limit_percent + '%' : '未启用'));
            setTxt('memStateTxt',
                mem.browser_running
                    ? `运行中 (${mem.browser_procs || 0} 进程)`
                    : '已关闭');
        }

        async function loadMemory() {
            try {
                const res = await bridge.apiGet('browser_memory');
                if (!res.success) throw new Error(res.error || '查询失败');
                renderMemory(res);
                showClosedAlert(res.last_close, res.browser_running);
            } catch (e) {
                if (memSummary) memSummary.textContent = '读取失败: ' + e.message;
            }
        }

        // ---- 浏览器被自动关闭的提示 ----
        // 自动关闭（内存/空闲）此前是静默的，用户只看到「画面没了」却不知原因。
        // 现在把关闭原因挂到状态里，前端主动展示，并支持「不再提示」。
        const tkClosedAlert = document.getElementById('tkClosedAlert');
        const tkClosedTitle = document.getElementById('tkClosedTitle');
        const tkClosedDesc = document.getElementById('tkClosedDesc');
        let tkClosedDismissedAt = 0;

        function showClosedAlert(lastClose, running) {
            if (!tkClosedAlert) return;
            if (!lastClose || running) {
                tkClosedAlert.style.display = 'none';
                return;
            }
            const at = lastClose.at || 0;
            if (at <= tkClosedDismissedAt) {
                tkClosedAlert.style.display = 'none';
                return;
            }
            const reason = lastClose.reason || '';
            const detail = lastClose.detail || '';
            const isIdle = reason === 'idle';

            tkClosedAlert.className = 'alert-card' + (isIdle ? ' warn' : '');
            tkClosedTitle.textContent = isIdle
                ? '💤 浏览器因长时间空闲已自动关闭'
                : '⚠️ 浏览器因内存占用过高已自动关闭';
            const when = at ? new Date(at * 1000).toLocaleTimeString() : '';
            tkClosedDesc.innerHTML =
                escapeHtml(detail || '') +
                (when ? `<br><span style="color:var(--text-3)">关闭时间：${escapeHtml(when)}</span>` : '') +
                '<br><span style="color:var(--text-3)">下次 AI 操作浏览器时会自动重新启动。' +
                (isIdle
                    ? '若不想被自动关闭，可在「配置」里调大「浏览器空闲超时」。'
                    : '若频繁出现，可在「配置」里调大「服务器内存占用上限」或调小「浏览器标签页上限」。') +
                '</span>';
            tkClosedAlert.style.display = '';
        }

        // ---- 待命卡片文案：区分「浏览器在跑」与「已关闭」----
        const tkIdleTitle = document.getElementById('tkIdleTitle');
        const tkIdleDesc = document.getElementById('tkIdleDesc');

        function renderIdleState(res) {
            if (!tkIdleTitle || !tkIdleDesc) return;
            const running = !!(res && res.browser_running);
            if (running) {
                tkIdleTitle.textContent = '✅ 浏览器已就绪';
                tkIdleDesc.textContent =
                    '当前没有进行中的接管请求。当 AI 遇到无法自动完成的步骤（如验证码）时，'
                    + '会主动请求接管，届时本页面会自动出现实时画面。';
            } else {
                // 别把「未启动」写成「已就绪」——用户会以为浏览器在后台空转占内存
                tkIdleTitle.textContent = '💤 浏览器未运行';
                tkIdleDesc.textContent =
                    '浏览器当前未在后台运行，不占用内存。下次 AI 操作浏览器时会自动启动'
                    + '（也可让 AI 先执行一次浏览器操作，或稍后点「刷新状态」查看）。';
            }
        }

        // ---- 状态查询 ----
        let tkStatusSeq = 0;
        async function loadTakeoverStatus() {
            const seq = ++tkStatusSeq;   // 并发保护：仅采纳最新一次查询的结果
            try {
                const res = await bridge.apiGet('takeover_status');
                if (seq !== tkStatusSeq || !takeoverVisible()) return;
                if (!res.success) throw new Error(res.error || '查询失败');
                tkState = res;

                if (!res.browser_enabled) {
                    if (tkActiveFlag || tkPreviewMode) exitTakeover();
                    setTkView('disabled');
                    return;
                }
                if (res.active && res.session && !res.session.ended) {
                    enterTakeover(res);
                } else if (res.browser_running) {
                    // 浏览器在跑但没有接管会话 → 常驻预览（只读画面）
                    enterPreview();
                } else {
                    if (tkActiveFlag || tkPreviewMode) exitTakeover();
                    setTkView('idle');
                    renderIdleState(res);
                }
                // 内存与关闭提示随状态一起刷新
                if (res.memory) {
                    renderMemory(res.memory);
                    showClosedAlert(res.memory.last_close, res.memory.browser_running);
                }
            } catch (e) {
                showTkStatus('状态查询失败: ' + e.message, 'error');
            }
        }

        // ==================== 标签页管理 ====================
        const tabList = document.getElementById('tabList');
        const tabStatusEl = document.getElementById('tabStatus');

        function showTabStatus(msg, type) {
            tabStatusEl.textContent = msg;
            tabStatusEl.className = `status show ${type}`;
            setTimeout(() => tabStatusEl.classList.remove('show'), 3000);
        }

        async function loadTabs() {
            if (!tabList) return;
            try {
                const res = await bridge.apiGet('tabs');
                if (!res.success) {
                    tabList.innerHTML = '<div class="empty">'
                        + escapeHtml(res.error || '加载失败') + '</div>';
                    return;
                }
                if (res.memory) {
                    renderMemory(res.memory);
                    showClosedAlert(res.memory.last_close, res.memory.browser_running);
                }
                const tabs = res.tabs || [];
                if (!tabs.length) {
                    tabList.innerHTML = '<div class="empty">'
                        + (res.running ? '暂无打开的标签页' : '浏览器未启动（AI 首次操作时会自动启动）')
                        + '</div>';
                    return;
                }
                tabList.innerHTML = tabs.map(t => {
                    const url = t.url || '';
                    const title = t.title || url || '(无标题)';
                    return `
                    <div class="tab-item ${t.active ? 'cur' : ''}">
                        <div class="tinfo">
                            <div class="ttitle">${escapeHtml(title)}</div>
                            <div class="turl">${escapeHtml(url)}</div>
                        </div>
                        ${t.active ? '<span class="tbadge">当前</span>' : `
                        <div class="tops">
                            <button class="btn btn-ghost btn-xs" data-tab-switch="${t.index}">切换</button>
                            <button class="btn btn-danger-ghost btn-xs" data-tab-close="${t.index}">关闭</button>
                        </div>`}
                    </div>`;
                }).join('');

                tabList.querySelectorAll('[data-tab-switch]').forEach(b => {
                    b.addEventListener('click', () =>
                        doTabAction('switch', { index: parseInt(b.dataset.tabSwitch, 10) }, '已切换'));
                });
                tabList.querySelectorAll('[data-tab-close]').forEach(b => {
                    b.addEventListener('click', () =>
                        doTabAction('close', { index: parseInt(b.dataset.tabClose, 10) }, '已关闭'));
                });
            } catch (e) {
                tabList.innerHTML = '<div class="empty">请求错误: '
                    + escapeHtml(e.message) + '</div>';
            }
        }

        async function doTabAction(action, payload, okMsg) {
            try {
                const res = await bridge.apiPost('tab_action',
                    Object.assign({ action }, payload));
                if (res.success) {
                    showTabStatus(res.message || okMsg, 'success');
                    loadTabs();
                } else {
                    showTabStatus(res.error || '操作失败', 'error');
                }
            } catch (e) {
                showTabStatus(e.message, 'error');
            }
        }

        if (document.getElementById('tabRefreshBtn')) {
            document.getElementById('tabRefreshBtn').addEventListener('click', loadTabs);

            document.getElementById('tabNewBtn').addEventListener('click', () => {
                const url = (document.getElementById('tabNewUrl').value || '').trim();
                doTabAction('new', { url }, '已新建标签页').then(() => {
                    document.getElementById('tabNewUrl').value = '';
                });
            });

            document.getElementById('tabCloseAllBtn').addEventListener('click', async () => {
                if (!await askConfirm(
                        '确定关闭<b>所有</b>标签页？<br>'
                        + '<span style="font-size:12px;color:var(--text-3)">'
                        + '会保留一个空白页以便继续操作。</span>',
                        { title: '关闭所有标签页', okText: '全部关闭' })) return;
                doTabAction('close_all', {}, '已关闭所有标签页');
            });

            document.getElementById('memRefreshBtn').addEventListener('click', loadMemory);

            // ---- 一键安装浏览器系统依赖（webkit/firefox 缺 gtk/gstreamer 等库时用）----
            document.getElementById('installDepsBtn').addEventListener('click', async () => {
                const hint = document.getElementById('installDepsHint');
                const btn = document.getElementById('installDepsBtn');
                const browser = (tkState && tkState.browser_type) || '';
                if (!await askConfirm(
                        '将为当前浏览器安装所需的<b>系统依赖库</b>（gtk / gstreamer 等）。<br>'
                        + '<span style="font-size:12px;color:var(--text-3)">'
                        + '仅在浏览器提示「缺少系统依赖 / Host system is missing dependencies」时需要。'
                        + '需要容器内有 root 权限与 apt，过程可能持续几分钟。</span>',
                        { title: '安装系统依赖', okText: '开始安装', danger: false })) return;
                btn.disabled = true;
                hint.textContent = '安装中，请稍候（可能几分钟）…';
                try {
                    const res = await bridge.apiPost('install_deps', { browser });
                    if (res.success) {
                        hint.textContent = res.message || '安装完成';
                        showTkStatus(res.message || '系统依赖安装完成', 'success');
                        loadMemory();
                    } else {
                        hint.textContent = '失败: ' + (res.error || '未知错误');
                        showTkStatus(res.error || '安装失败', 'error');
                    }
                } catch (e) {
                    hint.textContent = '请求错误: ' + e.message;
                } finally {
                    btn.disabled = false;
                }
            });

            document.getElementById('tkClosedDismiss').addEventListener('click', () => {
                const lc = tkState && tkState.memory && tkState.memory.last_close;
                tkClosedDismissedAt = (lc && lc.at) || Date.now() / 1000;
                tkClosedAlert.style.display = 'none';
            });
            document.getElementById('tkClosedReload').addEventListener('click', () => {
                loadTakeoverStatus(); loadTabs();
            });
        }

        // ---- 进入接管：订阅画面 ----
        // ---- 常驻预览：浏览器运行中、无接管会话时也能看画面（只读） ----
        let tkPreviewMode = false;
        function enterPreview() {
            if (tkActiveFlag) exitTakeover();
            tkActiveFlag = false;    // 预览只读：从接管切到预览必须退出可操作态
            tkPreviewMode = true;
            setTkView('active');
            tkReason.textContent =
                '👁 预览模式（只读）：画面跟随当前标签页。AI 请求接管后此处变为可操作';
            updateTimer(null);
            tkTimer.textContent = '预览中';
            tkTimer.className = 'tk-timer';
            tkMeta.textContent = '只读画面 · 操作需等待 AI 请求接管';
            if (!tkSubId && Date.now() - lastSubAttempt > 5000) {
                subscribeFrames();
            }
        }

        function enterTakeover(res) {
            if (tkPreviewMode || (tkActiveFlag && tkSessionId !== res.session.session_id)) exitTakeover();
            tkSessionId = res.session.session_id;
            tkPreviewMode = false;
            tkActiveFlag = true;
            tkActive.classList.add('interactive');
            setTkView('active');
            tkReason.textContent = res.reason ? ('AI 请求接管：' + res.reason) : 'AI 已请求用户接管';
            updateTimer(res.session);

            if (!tkSubId && Date.now() - lastSubAttempt > 5000) {
                // 连接遮罩只在订阅期间出现，首帧到达（hideOverlay）即撤掉；
                // 订阅失败由 lastSubAttempt 节流，每 5 秒最多重试一次。
                subscribeFrames();
            }
        }

        function showOverlay(text) {
            tkOverlayTxt.textContent = text;
            tkOverlay.classList.remove('hide');
        }
        function hideOverlay() { tkOverlay.classList.add('hide'); }

        // ---- 退出接管 ----
        function exitTakeover() {
            tkStatusSeq++;
            lastSubAttempt = 0;
            // 离开时仍需释放已发到远端的按下事件，取消尚未发送的点击。
            const release = tkSendQueue.find(item => ['end', 'cancel', 'up'].includes(item.data.kind));
            tkSendQueue.length = 0;
            if (release) {
                if (release.action === 'touch') release.data.kind = 'cancel';
                tkSendQueue.push(release);
            }
            cancelInput();
            tkSessionId = null;
            tkActive.classList.remove('interactive');
            document.body.classList.remove('tk-fs-css');
            updateTkFullLabel();
            tkActiveFlag = false;
            tkPreviewMode = false;
            tkSubGen++;              // 在途订阅落定后按代次识别并立即退订
            unsubscribeFrames();
            if (tkMtr.timer) { clearInterval(tkMtr.timer); tkMtr.timer = null; }
            tkCursor.classList.remove('on');
            setTkView('idle');
            resetMetrics();
        }

        // ==================== 接管实时指标（全部在用户端计算） ====================
        // 服务端只负责推帧与心跳，指标一律由浏览器端测量：
        // 这样「服务器卡住」与「本机网络慢」能被区分开，用户一眼看出问题在哪。
        const mtrLatency = document.getElementById('mtrLatency');
        const mtrLatencySub = document.getElementById('mtrLatencySub');
        const mtrFps = document.getElementById('mtrFps');
        const mtrFpsSub = document.getElementById('mtrFpsSub');
        const mtrBandwidth = document.getElementById('mtrBandwidth');
        const mtrBandwidthSub = document.getElementById('mtrBandwidthSub');
        const mtrFrames = document.getElementById('mtrFrames');
        const mtrFramesSub = document.getElementById('mtrFramesSub');

        // 画面是「页面变化驱动」的：静止页面不推新帧是正常现象，
        // 因此判断服务器死活要看 **状态心跳（state 事件）**，不是看帧。
        const TK_STALL_MS = 3000;        // 心跳超时 → 服务器可能卡住
        const TK_IDLE_HINT_MS = 3000;    // 无新帧但心跳正常 → 画面静止（正常）

        let tkMtr = {
            count: 0,             // 累计帧数
            lastAt: 0,            // 上一帧到达时间
            bytesWin: [],         // [时间, 字节] 窗口，用于算带宽
            beatAt: 0,            // 最近一次收到心跳的本地时刻
            latency: null,        // 最近一次实测心跳延迟（ms）
            offset: null,         // 两端时钟偏移（首次采样估计）
            lastServerTs: 0,      // 上一个心跳的服务端时间戳
            lastServerAt: 0,      // 上一个心跳的本地接收时刻
            sendInterval: null,   // 服务端心跳发送间隔估计（ms）
            timer: null,
        };

        function resetMetrics() {
            tkMtr.count = 0;
            tkMtr.lastAt = 0;
            tkMtr.bytesWin = [];
            tkMtr.beatAt = 0;
            tkMtr.latency = null;
            tkMtr.offset = null;
            tkMtr.lastServerTs = 0;
            tkMtr.lastServerAt = 0;
            tkMtr.sendInterval = null;
            if (mtrLatency) mtrLatency.textContent = '–';
            if (mtrFps) mtrFps.textContent = '–';
            if (mtrBandwidth) mtrBandwidth.textContent = '–';
            if (mtrFrames) mtrFrames.textContent = '0';
            if (mtrLatencySub) mtrLatencySub.textContent = '服务器心跳延迟';
            if (mtrFpsSub) mtrFpsSub.textContent = '实收帧 / 秒';
            if (mtrBandwidthSub) mtrBandwidthSub.textContent = '服务器 → 本机';
            setMtrClass(mtrLatency, '');
        }

        function setMtrClass(el, cls) {
            if (!el) return;
            el.className = 'v' + (cls ? ' ' + cls : '');
        }

        /** 统计实际收到的 SSE 画面数据字符数（ASCII，包含 Base64 开销）。 */
        function recordFrame(b64Len) {
            const now = performance.now();
            tkMtr.count += 1;
            tkMtr.lastAt = now;

            tkMtr.bytesWin.push([now, b64Len]);
            const cutoff = now - 5000;
            while (tkMtr.bytesWin.length && tkMtr.bytesWin[0][0] < cutoff) {
                tkMtr.bytesWin.shift();
            }
        }

        /**
         * 收到服务端 state 心跳。
         *
         * 延迟必须在**收到的那一刻**算好并缓存：若留到每秒刷新时再算，
         * 数值会随刷新时机波动（心跳间隔 0.5s / 刷新 1s，会夹带 0~500ms 抖动）。
         *
         * 算法：服务端 payload 带自身时间戳 ts，首次采样估出两端时钟偏移，
         * 之后「本地收到时刻 − ts」即为端到端单向延迟。
         */
        function recordState(st) {
            if (!st || typeof st.ts !== 'number') return;
            const nowLocal = Date.now();
            const nowPerf = performance.now();
            const serverMs = st.ts * 1000;

            // 首个心跳只用于对齐时钟，不计入延迟
            if (tkMtr.offset === null) {
                tkMtr.offset = nowLocal - serverMs;
            } else {
                const lat = nowLocal - serverMs - tkMtr.offset;
                // 只接受合理范围，剔除首次对齐误差造成的负值/离谱值
                if (lat >= 0 && lat < 60000) {
                    tkMtr.latency = lat;
                }
            }

            // 估计服务端心跳发送间隔（用连续两个心跳的服务端时间戳差）
            if (tkMtr.lastServerTs > 0) {
                const si = serverMs - tkMtr.lastServerTs;
                if (si > 0 && si < 10000) tkMtr.sendInterval = si;
            }
            tkMtr.lastServerTs = serverMs;
            tkMtr.lastServerAt = nowPerf;
            tkMtr.beatAt = nowPerf;
        }

        /** 每秒刷新一次指标面板 */
        function startMetrics() {
            if (tkMtr.timer) return;
            tkMtr.timer = setInterval(() => {
                if (!tkActiveFlag && !tkPreviewMode) return;
                refreshMetrics();
            }, 1000);
        }

        function refreshMetrics() {
            const now = performance.now();

            if (mtrFrames) mtrFrames.textContent = String(tkMtr.count);
            if (mtrFramesSub) {
                mtrFramesSub.textContent = tkMtr.count > 0 ? '本次接管' : '尚未收到画面';
            }

            // ---- 判活：状态心跳才是真心跳 ----
            const beatAge = tkMtr.beatAt > 0 ? (now - tkMtr.beatAt) : -1;
            const serverStalled = beatAge > TK_STALL_MS;
            const frameIdle = tkMtr.lastAt > 0 && (now - tkMtr.lastAt) > TK_IDLE_HINT_MS;

            // ---- 延迟：用收到心跳时实测并缓存的值 ----
            if (tkMtr.latency !== null) {
                if (mtrLatency) {
                    mtrLatency.textContent = tkMtr.latency.toFixed(0) + ' ms';
                    setMtrClass(mtrLatency, serverStalled ? 'danger'
                        : (tkMtr.latency > 2000 ? 'warn' : 'ok'));
                }
                if (mtrLatencySub) {
                    mtrLatencySub.textContent = serverStalled
                        ? '心跳中断 ' + (beatAge / 1000).toFixed(1) + 's'
                        : '服务器心跳延迟';
                }
            } else if (tkMtr.beatAt === 0) {
                if (mtrLatency) {
                    mtrLatency.textContent = serverStalled ? '无心跳' : '–';
                    setMtrClass(mtrLatency, serverStalled ? 'danger' : '');
                }
                if (mtrLatencySub && serverStalled) {
                    mtrLatencySub.textContent =
                        '心跳中断 ' + (beatAge / 1000).toFixed(1) + 's';
                }
            }

            // ---- 刷新率：最近 5 秒实收帧数 / 时长 ----
            const win = tkMtr.bytesWin;
            while (win.length && win[0][0] < now - 5000) win.shift();
            let fpsVal = 0;
            if (win.length >= 1) {
                const span = Math.max(1, (now - win[0][0]) / 1000);
                fpsVal = win.length / span;
            }
            if (mtrFps) {
                mtrFps.textContent = tkMtr.count === 0 ? '–' : fpsVal.toFixed(1) + ' fps';
                setMtrClass(mtrFps, serverStalled ? 'danger'
                    : (frameIdle && tkMtr.count > 0 ? 'warn' : 'ok'));
            }
            if (mtrFpsSub) {
                if (serverStalled) {
                    mtrFpsSub.textContent = '服务器无响应';
                } else if (frameIdle) {
                    mtrFpsSub.textContent = '画面无变化（正常）';
                } else {
                    mtrFpsSub.textContent = '实收帧 / 秒';
                }
            }

            // ---- 带宽：窗口内字节 / 窗口时长 ----
            if (mtrBandwidth) {
                if (win.length) {
                    const span = Math.max(1, (now - win[0][0]) / 1000);
                    const totalBytes = win.reduce((s, it) => s + it[1], 0);
                    const kbps = totalBytes / span / 1024;
                    mtrBandwidth.textContent = kbps >= 1024
                        ? (kbps / 1024).toFixed(2) + ' MB/s'
                        : kbps.toFixed(0) + ' KB/s';
                    setMtrClass(mtrBandwidth,
                        serverStalled ? 'danger' : (frameIdle ? 'warn' : 'ok'));
                } else {
                    mtrBandwidth.textContent = tkMtr.count ? '0 KB/s' : '–';
                }
            }
            if (mtrBandwidthSub) {
                if (serverStalled) {
                    mtrBandwidthSub.textContent = '无数据流入';
                } else if (frameIdle) {
                    mtrBandwidthSub.textContent = '静止画面无流量';
                } else {
                    mtrBandwidthSub.textContent = '服务器 → 本机';
                }
            }
        }

        // ---- SSE 画面订阅 ----
        let tkLegacyStream = false;
        function subscribeFrames() {
            lastSubAttempt = Date.now();
            if (!bridge.subscribeSSE) {
                showOverlay('当前运行环境不支持画面流');
                return;
            }
            resetMetrics();
            startMetrics();
            const gen = ++tkSubGen;  // 本次订阅的代次
            resetPainting();
            showOverlay('正在连接画面…');
            bridge.subscribeSSE(tkLegacyStream ? 'takeover_stream' : 'takeover_stream_fast', {
                onClose: () => {
                    if (gen === tkSubGen) {
                        cancelInput();
                        tkFrameReady = false;
                        tkSubGen++; tkSubId = null;
                        showOverlay('画面连接已关闭，正在重试…');
                    }
                },
                onError: () => {
                    if (gen !== tkSubGen) return;   // 旧订阅的残留回调，忽略
                    cancelInput();
                    tkFrameReady = false;
                    if (!tkMtr.count) tkLegacyStream = true;
                    tkSubGen++;
                    showOverlay('画面连接中断，正在重试…');
                    if (tkSubId && bridge.unsubscribeSSE) {
                        try { bridge.unsubscribeSSE(tkSubId); } catch (e) { /* 忽略 */ }
                    }
                    tkSubId = null;
                    lastSubAttempt = Date.now();
                },
                onMessage: (msg) => {
                    if (gen !== tkSubGen) return;
                    const evType = msg.eventType || 'message';
                    if (evType === 'frame' || evType === 'patch') {
                        if (msg.raw) {
                            // 指标在用户端计算：既量「帧到达节奏」也量「数据量」
                            recordFrame(msg.raw.length);
                            paintFrame(msg.raw, evType === 'patch', gen);
                        }
                    } else if (evType === 'state') {
                        const st = msg.parsed;
                        if (st && typeof st === 'object') {
                            if (st.preview) {
                                // 预览心跳：复用指标时钟，但不显示接管倒计时
                                if (st.ended) {
                                    exitTakeover();
                                    loadTakeoverStatus();
                                    return;
                                }
                                recordState(st);
                                tkTimer.textContent = '预览中';
                                tkTimer.className = 'tk-timer';
                                tkMeta.textContent = '只读画面 · 操作需等待 AI 请求接管';
                                return;
                            }
                            // 心跳：既用于算延迟/判活，也让内存进度条实时刷新
                            recordState(st);
                            tkState = Object.assign(tkState || {}, { session: st });
                            if (st.ended) {
                                exitTakeover();
                                return;
                            }
                            if (!tkPreviewMode) updateTimer(st);   // 预览态不显示接管倒计时
                            if (st.memory) {
                                renderMemory(st.memory);
                                showClosedAlert(st.memory.last_close,
                                                st.memory.browser_running);
                            }
                            refreshMetrics();
                        }
                    }
                }
            }, {}).then(id => {
                if (gen !== tkSubGen) {
                    // 落定前已退出/重订：立即退订该 id，避免订阅泄漏或双订阅
                    if (id && bridge.unsubscribeSSE) {
                        try { bridge.unsubscribeSSE(id); } catch (e) { /* 忽略 */ }
                    }
                    return;
                }
                tkSubId = id;
            }).catch(e => {
                if (gen !== tkSubGen) return;
                tkLegacyStream = true;
                tkSubId = null;
                lastSubAttempt = Date.now();
                showOverlay('画面订阅失败: ' + e.message);
            });
        }

        // 完整帧能覆盖所有旧画面，局部补丁则必须按序绘制。
        const tkContext = tkScreen.getContext('2d', { alpha: false });
        let tkFrameReady = false;
        let tkDecodeQueue = [];
        function resetPainting() {
            tkDecodeQueue = [];
            tkFrameReady = false;
            tkContext.clearRect(0, 0, tkScreen.width, tkScreen.height);
        }
        async function paintFrame(raw, patch, gen) {
            const queue = tkDecodeQueue;
            // 正在解码的帧允许画完，保留至多一个等待中的完整帧及其后续补丁。
            if (!patch && queue.length > 1) queue.splice(1);
            queue.push({raw, patch});
            if (queue.length > 1 && queue.length <= 12) return;
            try {
                if (queue.length > 12) throw new Error('画面解码积压');
                while (queue.length) {
                    const item = queue[0];
                    const [x, y, b64] = item.patch ? item.raw.split(',', 3) : [0, 0, item.raw];
                    const img = new Image();
                    img.src = (item.patch ? 'data:image/png;base64,' : 'data:image/jpeg;base64,') + b64;
                    await img.decode();
                    if (gen !== tkSubGen || queue !== tkDecodeQueue) return;
                    if (item.patch) {
                        if (!tkFrameReady || !(+x >= 0 && +y >= 0 && +x + img.width <= tkScreen.width
                            && +y + img.height <= tkScreen.height)) throw new Error('补丁失去基准帧');
                    } else if (tkScreen.width !== img.width || tkScreen.height !== img.height) {
                        tkScreen.width = img.width;
                        tkScreen.height = img.height;
                        tkScreen.style.setProperty('--frame-ratio', img.width / img.height);
                    }
                    tkContext.drawImage(img, +x, +y);
                    tkFrameReady = true;
                    hideOverlay();
                    queue.shift();
                }
            } catch (e) {
                if (gen !== tkSubGen || queue !== tkDecodeQueue) return;
                // 解码失败时丢掉整条差分链，重新订阅全帧。
                cancelInput();
                tkSubGen++;
                unsubscribeFrames();
                if (tkLegacyStream) {
                    lastSubAttempt = Date.now();
                    showOverlay('画面解码失败，正在重试…');
                } else {
                    tkLegacyStream = true;
                    subscribeFrames();
                }
            }
        }

        function unsubscribeFrames() {
            resetPainting();
            if (tkSubId && bridge.unsubscribeSSE) {
                try { bridge.unsubscribeSSE(tkSubId); } catch (e) { /* 忽略 */ }
            }
            tkSubId = null;
        }

        // ---- 倒计时显示 ----
        function updateTimer(session) {
            if (!session) return;
            const maxLeft = session.remaining_max;
            const idleLeft = session.remaining_idle;
            // 取更紧迫的那个作为提示
            const left = Math.min(maxLeft, idleLeft);
            const which = idleLeft <= maxLeft ? '空闲' : '总时长';
            tkTimer.textContent = `${which} ${Math.ceil(left)}s`;
            tkTimer.className = 'tk-timer' + (left <= 10 ? ' danger' : (left <= 30 ? ' warn' : ''));
            tkMeta.textContent = `已操作 ${session.action_count || 0} 次 · 已持续 ${Math.round(session.elapsed || 0)}s`;
        }

        // ---- 坐标归一化（关键：前端任意缩放都对应到浏览器坐标）----
        function normPoint(ev, clamp = false) {
            const rect = tkScreen.getBoundingClientRect();
            if (!rect.width || !rect.height) return null;
            const x = (ev.clientX - rect.left) / rect.width;
            const y = (ev.clientY - rect.top) / rect.height;
            if (!clamp && (x < 0 || x > 1 || y < 0 || y > 1)) return null;
            return { x: Math.min(1, Math.max(0, x)), y: Math.min(1, Math.max(0, y)) };
        }

        function moveCursor(ev) {
            const {clientX, clientY} = ev;
            if (typeof clientX !== 'number' || typeof clientY !== 'number') return;
            const stageRect = tkStage.getBoundingClientRect();
            tkCursor.style.left = (clientX - stageRect.left) + 'px';
            tkCursor.style.top = (clientY - stageRect.top) + 'px';
            tkCursor.classList.add('on');
        }

        // ---- 发送操作到后端 ----
        // 只合并相邻位置更新，保留按下、抬起和取消的顺序。
        let tkSendBusy = false;
        const tkSendQueue = [];
        const TK_QUEUE_MAX = 60;   // 防止极端情况无限堆积

        async function sendAction(action, data) {
            if (!tkActiveFlag || tkPreviewMode) return;   // 双保险：预览只读不可写
            const last = tkSendQueue[tkSendQueue.length - 1];
            if (action === 'wheel' && last?.action === 'wheel') {
                last.data = {...data, dx: last.data.dx + data.dx, dy: last.data.dy + data.dy};
                return;
            }
            if (data.kind === 'move' && last?.action === action && last.data.kind === 'move'
                && last.data.gesture === data.gesture) {
                last.data = data;
                return;
            }
            if (tkSendQueue.length >= TK_QUEUE_MAX && !['end', 'cancel', 'up'].includes(data.kind)) {
                showTkStatus('网络繁忙，请稍后再操作', 'error');
                return;
            }
            tkSendQueue.push({ action, data, session_id: tkSessionId });
            if (tkSendBusy) return;   // 已有发送循环在跑，由它继续消费

            tkSendBusy = true;
            try {
                while (tkSendQueue.length) {
                    const item = tkSendQueue.shift();
                    try {
                        const res = await bridge.apiPost('takeover_action', item);
                        if (item.session_id !== tkSessionId) continue;
                        if (res && res.success === false && res.error) {
                            if (/已结束/.test(res.error)) { exitTakeover(); tkSendQueue.length = 0; break; }
                            if (item.action === 'touch') showTkStatus(res.error, 'error');
                        }
                    } catch (e) {
                        if (item.session_id === tkSessionId && item.action === 'touch') {
                            showTkStatus('触摸传输中断，请重新操作', 'error');
                            if (item.data.kind !== 'cancel') cancelTouches(item.data.gesture);
                        }
                    }
                }
            } finally {
                tkSendBusy = false;
            }
        }

        // ---- 鼠标点击 / 长按 / 拖动 ----
        const LONG_PRESS_MS = 400;
        const MOVE_TOLERANCE = 8;   // 显示像素

        let gesture = null;

        function gestureStart(pt, ev) {
            gesture = {
                startPt: pt,
                moved: false,
                pressed: false,
                startClient: { x: ev.clientX, y: ev.clientY },
                longPressTimer: null,
            };
            // 长按判定：按住超过阈值且未移动
            gesture.longPressTimer = setTimeout(() => {
                if (gesture && !gesture.moved) {
                    gesture.pressed = true;
                    sendAction('mouse', { kind: 'down', x: pt.x, y: pt.y });
                }
            }, LONG_PRESS_MS);
        }

        function gestureMove(pt, ev) {
            if (!gesture) return;
            const dx = ev.clientX - gesture.startClient.x;
            const dy = ev.clientY - gesture.startClient.y;
            if (Math.hypot(dx, dy) > MOVE_TOLERANCE) {
                if (!gesture.moved) {
                    gesture.moved = true;
                    if (!gesture.pressed) {
                        gesture.pressed = true;
                        sendAction('mouse', {kind: 'down', ...gesture.startPt});
                    }
                    if (gesture.longPressTimer) { clearTimeout(gesture.longPressTimer); gesture.longPressTimer = null; }
                }
            }
            if (gesture.moved) {
                sendAction('mouse', { kind: 'move', x: pt.x, y: pt.y });
            }
        }

        function gestureEnd(pt) {
            if (!gesture) return;
            if (gesture.longPressTimer) { clearTimeout(gesture.longPressTimer); gesture.longPressTimer = null; }

            if (gesture.pressed) {
                sendAction('mouse', { kind: 'up', ...(pt || gesture.startPt) });
            } else if (pt) {
                // 单击
                sendAction('mouse', { kind: 'click', x: pt.x, y: pt.y });
            }
            gesture = null;
        }

        // 鼠标事件
        tkStage.addEventListener('mousedown', ev => {
            if (!tkActiveFlag || ev.sourceCapabilities?.firesTouchEvents || !tkFrameReady) return;
            const pt = normPoint(ev);
            if (!pt) return;
            ev.preventDefault();
            if (ev.button === 2) { sendAction('mouse', { kind: 'click', x: pt.x, y: pt.y, button: 'right' }); return; }
            gestureStart(pt, ev);
        });
        tkStage.addEventListener('mousemove', ev => {
            if (!tkActiveFlag) return;
            moveCursor(ev);
            const pt = normPoint(ev);
            if (!pt) return;
            if (gesture) gestureMove(pt, ev);
        });
        window.addEventListener('mouseup', ev => {
            if (!tkActiveFlag || !gesture) return;
            gestureEnd(normPoint(ev, gesture.pressed));
        });
        tkStage.addEventListener('contextmenu', ev => ev.preventDefault());

        // 将手指交给远端 Chromium 识别。稳定触点顺序，双指松开任一指时整组结束。
        let contacts = null;
        let touchSerial = 0;
        function cancelTouches(id = contacts?.id) {
            if (!id) return;
            if (contacts?.id === id) contacts = null;
            sendAction('touch', { kind: 'cancel', gesture: id });
            tkCursor.classList.remove('on');
        }
        function cancelInput() {
            cancelTouches();
            gestureEnd(null);
            tkCursor.classList.remove('on');
        }
        window.addEventListener('blur', cancelInput);
        window.addEventListener('orientationchange', cancelInput);

        function forwardTouches(ev, kind) {
            const current = Array.from(ev.touches);
            const fingers = contacts.ids.map(id => current.find(t => t.identifier === id));
            const points = fingers.map(t => t && normPoint(t, kind === 'move'));
            if (points.some(p => !p)) { cancelTouches(); return; }
            moveCursor(fingers[0]);
            sendAction('touch', {kind, points, gesture: contacts.id});
        }
        tkStage.addEventListener('touchstart', ev => {
            if (!tkActiveFlag || !tkFrameReady) return;
            ev.preventDefault();
            if (ev.touches.length > 2) { cancelTouches(); return; }
            const kind = contacts ? 'add' : 'start';
            if (!contacts) {
                if (ev.touches.length !== ev.changedTouches.length ||
                    !Array.from(ev.changedTouches).every(t => normPoint(t))) return;
                contacts = {id: `${Date.now()}-${++touchSerial}`, ids: []};
            }
            for (const t of ev.changedTouches) contacts.ids.push(t.identifier);
            forwardTouches(ev, kind);
        }, { passive: false });
        tkStage.addEventListener('touchmove', ev => {
            if (!contacts) return;
            ev.preventDefault();
            forwardTouches(ev, 'move');
        }, { passive: false });
        tkStage.addEventListener('touchend', ev => {
            if (!contacts) return;
            ev.preventDefault();
            const outside = Array.from(ev.changedTouches).some(t => !normPoint(t));
            sendAction('touch', {kind: outside ? 'cancel' : 'end', gesture: contacts.id});
            contacts = null;
            tkCursor.classList.remove('on');
        }, { passive: false });
        tkStage.addEventListener('touchcancel', () => cancelTouches());

        // 滚轮
        tkStage.addEventListener('wheel', ev => {
            if (!tkActiveFlag || !tkFrameReady) return;
            ev.preventDefault();
            const pt = normPoint(ev) || { x: 0.5, y: 0.5 };
            sendAction('wheel', { x: pt.x, y: pt.y, dx: ev.deltaX, dy: ev.deltaY });
        }, { passive: false });

        // ---- 键盘 ----
        // 电脑端：直接捕获物理键盘并透传给远端浏览器（打字即所见，体验接近原生）
        // 手机端：用下方虚拟键盘按钮发送单个按键
        const TK_KEY_MAP = {
            ' ': 'Space',
            'Spacebar': 'Space',
            'Esc': 'Escape',
            'Del': 'Delete',
            'Up': 'ArrowUp',
            'Down': 'ArrowDown',
            'Left': 'ArrowLeft',
            'Right': 'ArrowRight',
            'Cr': 'Enter',
        };
        // 这些键在远端的默认行为会滚动/翻页，需要拦掉本地默认行为
        const TK_PREVENT_DEFAULT = new Set([
            'ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight',
            'Space', 'PageUp', 'PageDown', 'Home', 'End',
            'Backspace', 'Delete', 'Tab', 'Enter',
        ]);
        // 这些键不拦截（避免影响用户操作本地界面，如刷新、开发者工具、复制）
        const TK_PASSTHROUGH_SKIP = new Set([
            'F5', 'F11', 'F12', 'ContextMenu',
        ]);

        function sendKey(text, key) {
            if (!tkActiveFlag) return;
            const payload = {};
            if (text) payload.text = text;
            if (key) payload.key = key;
            if (!payload.text && !payload.key) return;
            sendAction('key', payload);
        }

        // 电脑端：物理键盘直通（需同时满足：接管中 + 停留在接管页 + 焦点不在本地输入框）
        function isTakeoverPageVisible() {
            const page = document.getElementById('takeoverPage');
            return !!(page && page.classList.contains('active'));
        }

        document.addEventListener('keydown', ev => {
            if (!tkActiveFlag || !isTakeoverPageVisible()) return;
            // 确认弹窗打开期间按键不透传远端（Esc 关弹窗由专用处理器负责）
            if (confirmMask.classList.contains('show')) return;
            // 焦点在本地输入框（打字框/搜索框等）时不劫持
            const target = ev.target;
            if (target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA'
                           || target.isContentEditable)) return;
            if (TK_PASSTHROUGH_SKIP.has(ev.key)) return;

            // 组合键（Ctrl/Cmd/Alt）交给本地，避免抢掉刷新、复制等操作
            if (ev.ctrlKey || ev.metaKey || ev.altKey) return;

            const key = TK_KEY_MAP[ev.key] || ev.key;

            // 原生全屏中 Esc 由浏览器退出全屏，不转发远端
            if (key === 'Escape' && (document.fullscreenElement || document.webkitFullscreenElement)) return;

            // 单字符键 → 走“文本输入”，让远端按键入处理（兼容中文与输入法）
            if (key.length === 1) {
                sendKey(key, null);
            } else {
                sendKey(null, key);
            }

            if (TK_PREVENT_DEFAULT.has(key)) ev.preventDefault();
        }, true);

        // 手机端物理键盘一般不存在；若外接键盘则同样直通
        tkKeyInput.addEventListener('keydown', ev => {
            if (ev.key === 'Enter' && !ev.isComposing && ev.keyCode !== 229) {
                ev.preventDefault();
                const v = tkKeyInput.value;
                if (v) { sendKey(v, null); tkKeyInput.value = ''; }
                else { sendKey(null, 'Enter'); }
            }
        });
        document.getElementById('tkKeySend').addEventListener('click', () => {
            const v = tkKeyInput.value;
            if (!v) return;
            sendKey(v, null);
            tkKeyInput.value = '';
        });
        document.getElementById('tkKeyClear').addEventListener('click', () => {
            tkKeyInput.value = '';
            tkKeyInput.focus();
        });

        // 虚拟键盘按钮（两套布局共用同一套事件）
        document.querySelectorAll('.tk-key').forEach(btn => {
            btn.addEventListener('click', () => {
                const k = btn.dataset.key;
                if (!k) return;
                sendKey(null, k);
                // 点虚拟键后把焦点还给输入框，方便继续打字
                if (document.activeElement === btn) btn.blur();
            });
        });

        // 键盘提示：告诉用户当前设备下怎么输入
        (function initKbdHint() {
            const hint = document.getElementById('tkKbdHint');
            if (!hint) return;
            const mobile = window.matchMedia('(max-width: 900px), (pointer: coarse)');
            const update = () => hint.textContent = mobile.matches
                ? '点上方输入框打字，或用下方按键'
                : '直接敲键盘即可（特殊键见下方按钮）';
            update();
            mobile.addEventListener('change', update);
        })();

        // ---- 结束 / 全屏 / 刷新 ----
        document.getElementById('tkEndBtn').addEventListener('click', async () => {
            if (!await askConfirm('确定结束接管，把操作权交还给 AI？', { title: '结束接管' })) return;
            try {
                const res = await bridge.apiPost('takeover_end', {});
                if (res.success) {
                    exitTakeover();
                    showTkStatus(res.message || '已结束接管', 'success');
                } else showTkStatus(res.error || '结束失败', 'error');
            } catch (e) { showTkStatus(e.message, 'error'); }
        });

        document.getElementById('tkFullBtn').addEventListener('click', async () => {
            const fsEl = document.fullscreenElement || document.webkitFullscreenElement;
            if (fsEl) {
                try { await (document.exitFullscreen ? document.exitFullscreen() : document.webkitExitFullscreen()); } catch (e) {}
                return;
            }
            // 依次尝试标准 API 与各厂商前缀（iPad Safari 只认 webkitRequestFullscreen）
            const req = tkStage.requestFullscreen || tkStage.webkitRequestFullscreen || tkStage.webkitRequestFullScreen
                || tkStage.mozRequestFullScreen || tkStage.msRequestFullscreen;
            if (req) {
                try {
                    await req.call(tkStage); // Promise 拒绝必须捕获，否则静默失败
                    return;
                } catch (e) {
                    // 插件 iframe 未获得原生全屏权限时也使用下方 CSS 全屏。
                }
            }
            // 兜底：CSS 伪全屏（iPhone Safari 不支持任意元素原生全屏）
            const on = document.body.classList.toggle('tk-fs-css');
            if (on) showTkStatus('已进入伪全屏（此浏览器不支持原生全屏）', 'info');
            updateTkFullLabel();
        });
        function updateTkFullLabel() {
            const on = !!(document.fullscreenElement || document.webkitFullscreenElement) || document.body.classList.contains('tk-fs-css');
            document.getElementById('tkFullBtn').textContent = on ? '退出全屏' : '全屏';
        }
        document.addEventListener('fullscreenchange', updateTkFullLabel);
        document.addEventListener('webkitfullscreenchange', updateTkFullLabel);
        // 伪全屏退出按钮：阻断冒泡，防止误把点击透传给远端浏览器
        const tkFsExitBtn = document.getElementById('tkFsExit');
        ['mousedown', 'mouseup', 'touchstart', 'touchend', 'click'].forEach(t =>
            tkFsExitBtn.addEventListener(t, ev => ev.stopPropagation()));
        tkFsExitBtn.addEventListener('click', () => {
            document.body.classList.remove('tk-fs-css');
            // 原生全屏态下按钮同样可见可点：一并退出原生全屏
            const fsEl = document.fullscreenElement || document.webkitFullscreenElement;
            if (fsEl) {
                try {
                    const p = document.exitFullscreen
                        ? document.exitFullscreen()
                        : document.webkitExitFullscreen();
                    if (p && p.catch) p.catch(() => {});
                } catch (e) { /* 忽略 */ }
            }
            updateTkFullLabel();
        });

        document.getElementById('tkRefreshBtn').addEventListener('click', loadTakeoverStatus);
        document.getElementById('tkRetryBtn').addEventListener('click', loadTakeoverStatus);

        // ---- 自动检测最佳画质 ----
        // 思路：持续 15 秒向服务端连续请求已知大小的数据块（含 SSE 通道
        // 与用户本地网络的端到端链路），用「总字节 / 总耗时」算平均吞吐，
        // 按目标帧率反推可持续的单帧大小，取 80% 作为预算，
        // 再映射为 JPEG quality + 最大宽度。
        // 15 秒长检测的原因：几秒的抽样容易把瞬时峰值当容量，投屏一段时间后
        // 才暴露卡顿；持续压测测出的是真正扛得住的吞吐。
        document.getElementById('tkProbeBtn').addEventListener('click', async () => {
            const info = document.getElementById('tkProbeInfo');
            const btn = document.getElementById('tkProbeBtn');
            btn.disabled = true;
            info.textContent = '检测中…';
            try {
                const SAMPLE_KB = 120;      // 单次样本大小
                const DURATION_MS = 15000;  // 持续检测时长：15 秒
                const TARGET_FPS = 10;      // 目标帧率（变化驱动，10fps 足够流畅）

                // 15 秒持续压测：连续请求样本直到时长耗尽，
                // 用「总字节 / 总耗时」算平均吞吐（比旧版 5 次抽样取峰值真实）
                let totalBytes = 0, rounds = 0, failRounds = 0;
                const t0 = performance.now();
                while (performance.now() - t0 < DURATION_MS) {
                    // 单次请求 3 秒超时：接口挂起不会把按钮永久卡死
                    let res = null;
                    try {
                        res = await Promise.race([
                            bridge.apiPost('takeover_probe', { size_kb: SAMPLE_KB }),
                            new Promise((_, rej) => setTimeout(() => rej(new Error('单次探测超时')), 3000)),
                        ]);
                    } catch (e) { res = null; }
                    if (!res || !res.success || !res.payload) {
                        failRounds++;   // 计为失败样本，继续下一次探测
                        continue;
                    }
                    totalBytes += res.payload.length * 0.75;   // base64 → 原始字节
                    rounds++;
                    const el = performance.now() - t0;
                    const avgKBps = (totalBytes / 1024) / Math.max(el / 1000, 0.001);
                    info.textContent = `检测中… ${Math.round(el / 1000)}s / 15s（平均 ${avgKBps.toFixed(0)} KB/s，已测 ${rounds} 次）`;
                }

                if (!rounds) throw new Error('探测失败：无有效样本');
                const sec = (performance.now() - t0) / 1000;
                const avgKBps = (totalBytes / 1024) / Math.max(sec, 0.001);  // 持续平均吞吐

                // 单帧预算：取 80% 吞吐，按目标帧率分摊
                const budgetKB = (avgKBps * 0.8) / TARGET_FPS;
                const budgetBytes = budgetKB * 1024;

                // 映射到画质与宽度：经验值 —— 1280 宽下 quality 70 约 90-160KB/帧
                let quality, width;
                if (budgetBytes >= 160 * 1024)      { quality = 82; width = 1280; }
                else if (budgetBytes >= 110 * 1024) { quality = 74; width = 1280; }
                else if (budgetBytes >= 70 * 1024)  { quality = 68; width = 1024; }
                else if (budgetBytes >= 45 * 1024)  { quality = 62; width = 960;  }
                else if (budgetBytes >= 28 * 1024)  { quality = 55; width = 800;  }
                else if (budgetBytes >= 16 * 1024)  { quality = 48; width = 720;  }
                else                                { quality = 40; width = 640;  }

                document.getElementById('takeover_jpeg_quality').value = quality;
                document.getElementById('takeover_max_width').value = width;

                info.textContent = '';
                const msg = `检测完成：15 秒持续实测平均 ${avgKBps.toFixed(0)} KB/s（共 ${rounds} 次），` +
                            `按 ${TARGET_FPS}fps 预留 80% 预算 → 画质 ${quality}、宽度 ${width}px。记得点「保存配置」。`;
                if (typeof askConfirm === 'function') {
                    await askConfirm(msg, { title: '检测结果', okText: '知道了', danger: false });
                } else {
                    info.textContent = msg;
                }
            } catch (e) {
                info.textContent = '';
                showConfigStatus('画质检测失败: ' + e.message, 'error');
            } finally {
                btn.disabled = false;
                if (info.textContent.startsWith('检测中')) info.textContent = '';
            }
        });

        // ---- 轮询：无 SSE 时也能感知状态变化 ----
        function takeoverVisible() {
            return !document.hidden && document.getElementById('takeoverPage')?.classList.contains('active');
        }
        document.addEventListener('visibilitychange', () => {
            if (takeoverVisible()) loadTakeoverStatus();
            else if (tkActiveFlag || tkPreviewMode) exitTakeover();
        });
        window.addEventListener('pagehide', exitTakeover);
        function startTkPolling() {
            if (tkPollTimer) return;
            tkPollTimer = setInterval(() => {
                // 只在接管页可见时轮询
                if (!takeoverVisible()) return;
                loadTakeoverStatus();
            }, 2000);
        }
        startTkPolling();

        // ==================== 定时消息 ====================
        const scheduleStatus = document.getElementById('scheduleStatus');
        function showScheduleStatus(msg, type) {
            scheduleStatus.textContent = msg;
            scheduleStatus.className = `status show ${type}`;
            setTimeout(() => scheduleStatus.classList.remove('show'), 3000);
        }

        async function loadSchedules() {
            const container = document.getElementById('scheduleList');
            try {
                const res = await bridge.apiGet('scheduled_messages');
                if (!res.success) {
                    container.innerHTML = '<div class="empty">加载失败: ' + escapeHtml(res.error || '未知错误') + '</div>';
                    return;
                }
                const tasks = res.tasks || [];
                if (tasks.length === 0) {
                    container.innerHTML = '<div class="empty">暂无未执行定时消息</div>';
                    return;
                }
                container.innerHTML = tasks.map(t => `
                    <div class="list-item">
                        <div class="info">
                            <strong>${escapeHtml(t.message)}</strong>
                            <div class="meta">目标:${escapeHtml(t.target_id)} | 时间:${escapeHtml(t.send_time)} | 类型:${t.chat_type === 'group' ? '群聊' : '私聊'}</div>
                        </div>
                        <div class="actions"><button class="btn btn-danger-ghost btn-xs" data-tid="${escapeHtml(t.task_id)}">取消</button></div>
                    </div>`).join('');
                container.querySelectorAll('[data-tid]').forEach(b => b.addEventListener('click', () => cancelSchedule(b.dataset.tid)));
            } catch (e) {
                container.innerHTML = '<div class="empty">请求错误: ' + escapeHtml(e.message) + '</div>';
            }
        }

        async function cancelSchedule(id) {
            if (!await askConfirm('确定取消该定时消息？', { title: '取消定时消息' })) return;
            try {
                const res = await bridge.apiPost('cancel_scheduled_message', { task_id: id });
                if (res.success) {
                    showScheduleStatus(res.message || '已取消', 'success');
                    loadSchedules();
                } else {
                    showScheduleStatus(res.error || '取消失败', 'error');
                }
            } catch (e) {
                showScheduleStatus(e.message, 'error');
            }
        }

        document.getElementById('addScheduleBtn').addEventListener('click', async () => {
            const target = val('newTargetId').trim();
            const message = val('newMessage').trim();
            const sendTime = val('newSendTime').trim();
            const chatType = val('newChatType');
            if (!target || !message || !sendTime) {
                showScheduleStatus('请填写完整信息', 'error');
                return;
            }
            try {
                const res = await bridge.apiPost('add_scheduled_message', {
                    target_id: target,
                    message: message,
                    send_time: sendTime,
                    chat_type: chatType
                });
                if (res.success) {
                    showScheduleStatus(res.message || '定时消息已创建', 'success');
                    document.getElementById('newTargetId').value = '';
                    document.getElementById('newMessage').value = '';
                    document.getElementById('newSendTime').value = '';
                    loadSchedules();
                } else {
                    showScheduleStatus(res.error || '创建失败', 'error');
                }
            } catch (e) {
                showScheduleStatus(e.message, 'error');
            }
        });

        // ==================== 自定义工具（v5.9.0） ====================
        // 说明：本页后端接口尚未接入。当 custom_tools_list 调用失败时，
        // 自动进入「界面预览模式」——用示例数据渲染，并挂一条醒目横幅。
        // 接口就绪后横幅自动隐藏、切真实数据，无需改代码。
        let ctItems = [];            // 工具列表（真实或示例）
        let ctEditing = null;        // 正在编辑的 tool_name；null = 新建
        let ctPreview = false;       // 是否处于预览模式
        let ctIntroTimer = null;     // 参数推导防抖计时器
        let ctEnabledFlag = true;    // 后端报告的功能总开关
        let ctAllowGlobal = false;   // 是否允许把工具设为「全局」档

        // 预览模式的示例数据（仅供看界面）
        const CT_DEMO = [
            {
                tool_name: 'Wyc_custom_tool_tian_qi_cha_xun',
                display_name: '天气查询',
                description: '查询指定城市的实时天气。当用户询问某地天气、气温、是否下雨时调用。',
                keywords: ['天气', '气温', '下雨', 'weather'],
                permission: 'admin', enabled: true, timeout: 30, source: 'manual',
                registered: true,
                last_run: { at: Math.floor(Date.now() / 1000) - 412, status: 'success', ms: 412 },
                code: 'def main(city: str, days: int = 1) -> dict:\n    """查询指定城市的实时天气。\n\n    Args:\n        city(string): 城市名，如「北京」\n        days(integer): 查询未来几天，默认 1\n    """\n    import urllib.request\n    url = f"https://wttr.in/{city}?format=j1"\n    with urllib.request.urlopen(url, timeout=8) as r:\n        data = r.read().decode("utf-8")\n    return {"status": "success", "message": data[:200]}\n'
            },
            {
                tool_name: 'Wyc_custom_tool_ji_suan_biao_da_shi',
                display_name: '计算表达式',
                description: '计算一个数学表达式并返回结果。支持 +-*/ 与常用数学函数。',
                keywords: ['计算', '算一下', '数学', 'calculator'],
                permission: 'admin', enabled: true, timeout: 10, source: 'manual',
                registered: true, last_run: null,
                code: 'import re\n\ndef main(text: str) -> dict:\n    """提取文本中的数字。\n\n    Args:\n        text(string): 要处理的文本\n    """\n    found = re.findall(r"\\\\d+", text)\n    if not found:\n        return {"status": "success", "message": "没有找到数字"}\n    return {"status": "success", "message": "找到：" + ", ".join(found)}\n'
            },
            {
                tool_name: 'Wyc_custom_tool_zhun_bei_zhong_de_gong_ju',
                display_name: '未启用的示例工具',
                description: '这是一个处于禁用状态的示例，用于展示列表中的状态差异。',
                keywords: ['示例'],
                permission: 'disabled', enabled: false, timeout: 30, source: 'manual',
                registered: false, last_run: { at: Math.floor(Date.now() / 1000) - 9000, status: 'error', ms: 30012 },
                code: 'def main() -> dict:\n    """示例。"""\n    return {"status": "success", "message": "ok"}\n'
            }
        ];

        const CT_CODE_TPL = [
            'def main(city: str, days: int = 1) -> dict:',
            '    """查询指定城市的实时天气。',
            '',
            '    Args:',
            '        city(string): 城市名，如「北京」',
            '        days(integer): 查询未来几天，默认 1',
            '    """',
            '    # 在这里写你的逻辑；可用的库见页面说明',
            '    result = f"{city} 未来 {days} 天晴"',
            '    return {"status": "success", "message": result}',
            ''
        ].join('\n');

        // ---------- 工具函数 ----------
        function ctEl(id) { return document.getElementById(id); }

        // 带超时的 API 封装。后端接口未接入时，Dashboard 返回 404 会让 Promise
        // reject（走 catch → 预览模式）；但若接口存在却挂起，页面会永久空白。
        // 这里加超时兜底，保证任何情况下都能渲染出界面。
        function ctRace(p, ms) {
            return Promise.race([
                p,
                new Promise((_, rej) => setTimeout(
                    () => rej(new Error('接口无响应（后端可能尚未接入）')), ms || 8000))
            ]);
        }
        function ctGet(endpoint, params, ms) { return ctRace(bridge.apiGet(endpoint, params), ms); }
        function ctPost(endpoint, body, ms) { return ctRace(bridge.apiPost(endpoint, body), ms); }

        function ctShowStatus(msg, type) {
            const el = ctEl('customStatus');
            el.textContent = msg;
            el.className = 'status show ' + (type || 'success');
            setTimeout(() => el.classList.remove('show'), 3500);
        }

        function ctSetFoot(msg, type) {
            const el = ctEl('ctFootStatus');
            el.textContent = msg || '';
            el.className = 'ct-foot-status' + (type ? ' ' + type : '');
        }

        function ctFmtTime(ts) {
            if (!ts) return '从未运行';
            const d = new Date(ts * 1000);
            const p = n => String(n).padStart(2, '0');
            return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) +
                   ' ' + p(d.getHours()) + ':' + p(d.getMinutes());
        }

        const CT_PERM_LABEL = { global: '全局', groupadmin: '群主/管理员', admin: '超管', disabled: '禁用' };

        // ---------- 列表 ----------
        async function loadCustomTools() {
            try {
                const res = await ctGet('custom_tools_list');
                if (!res || !res.success) throw new Error((res && res.error) || '接口未就绪');
                ctItems = res.items || [];
                ctPreview = false;
                // 功能总开关：关闭时提前告知，避免写完代码点保存才被拒
                ctEnabledFlag = res.enabled !== false;
                ctAllowGlobal = res.allow_global === true;
            } catch (e) {
                // 后端未接入：降级为预览模式，保证界面可查看
                ctItems = CT_DEMO.slice();
                ctPreview = true;
                ctEnabledFlag = true;
                ctAllowGlobal = false;
            }
            const bar = ctEl('customPreviewBar');
            if (bar) bar.style.display = ctPreview ? 'flex' : 'none';
            const dbar = ctEl('customDisabledBar');
            if (dbar) dbar.style.display = (!ctPreview && !ctEnabledFlag) ? 'flex' : 'none';
            // 未启用时禁用会写盘的按钮（试运行/保存/新建都走后端）
            ['customNewBtn'].forEach(id => {
                const b = ctEl(id);
                if (b) b.disabled = (!ctPreview && !ctEnabledFlag);
            });
            renderCustomList();
            ctUpdateStat();
        }

        function ctUpdateStat() {
            const total = ctItems.length;
            const reg = ctItems.filter(it => it.registered && it.enabled).length;
            const off = ctItems.filter(it => !it.enabled).length;
            ctEl('customStat').textContent = '共 ' + total + ' 个 · 已注册 ' + reg + ' 个 · 已禁用 ' + off + ' 个';
            ctEl('customCountTag').textContent = String(total);
        }

        function renderCustomList() {
            const list = ctEl('customList');
            const kw = (ctEl('customFilter').value || '').trim().toLowerCase();
            const visible = ctItems.filter(it => {
                if (!kw) return true;
                return (it.display_name || '').toLowerCase().includes(kw)
                    || (it.description || '').toLowerCase().includes(kw)
                    || (it.tool_name || '').toLowerCase().includes(kw)
                    || (it.keywords || []).join(',').toLowerCase().includes(kw);
            });
            if (!visible.length) {
                list.innerHTML = '<div class="empty" style="grid-column:1/-1">'
                    + (ctItems.length ? '没有匹配的工具' : '还没有自定义工具，点「新建工具」开始（写好后可参考 docs/自定义工具开发指南.md）')
                    + '</div>';
                return;
            }
            let html = '';
            for (const it of visible) {
                const tn = escapeHtml(it.tool_name);
                html += '<div class="tool-item ct-item" data-ct-item="' + tn + '">';
                // 标题行
                html += '<div class="ct-head">';
                html += '<span class="ct-name">' + escapeHtml(it.display_name || it.tool_name) + '</span>';
                if (it.enabled) {
                    html += it.registered
                        ? '<span class="adp-badge ok">已注册</span>'
                        : '<span class="adp-badge warn">未注册</span>';
                } else {
                    html += '<span class="adp-badge">已禁用</span>';
                }
                if (it.permission === 'admin') html += '<span class="adp-badge warn">超管</span>';
                else if (it.permission === 'global') html += '<span class="adp-badge">全局</span>';
                else if (it.permission === 'disabled') html += '<span class="adp-badge">禁用</span>';
                html += '</div>';
                // 注册名
                html += '<div class="ct-toolname">' + tn + '</div>';
                // 描述
                if (it.description) html += '<div class="ct-desc">' + escapeHtml(it.description) + '</div>';
                // 元信息
                const lr = it.last_run;
                html += '<div class="ct-meta">';
                html += '<span>超时 <b>' + (it.timeout || 30) + 's</b></span>';
                html += '<span>权限 <b>' + (CT_PERM_LABEL[it.permission] || it.permission) + '</b></span>';
                if (lr) {
                    const ok = lr.status === 'success';
                    html += '<span>上次 <b style="color:' + (ok ? 'var(--success)' : 'var(--danger)') + '">'
                        + (ok ? '✅' : '❌') + ' ' + (lr.ms || 0) + 'ms</b></span>';
                    html += '<span>' + ctFmtTime(lr.at) + '</span>';
                } else {
                    html += '<span>从未运行</span>';
                }
                html += '</div>';
                // 操作
                html += '<div class="ct-actions">';
                html += '<button class="btn btn-ghost btn-xs" data-ct-act="edit">编辑</button>';
                html += '<button class="btn btn-ghost btn-xs" data-ct-act="test">试跑</button>';
                html += '<button class="btn btn-danger-ghost btn-xs" data-ct-act="del">删除</button>';
                html += '</div>';
                html += '</div>';
            }
            list.innerHTML = html;
        }

        // 列表事件委托（卡片内三个按钮）
        ctEl('customList').addEventListener('click', async e => {
            const btn = e.target.closest('[data-ct-act]');
            if (!btn) return;
            const card = btn.closest('[data-ct-item]');
            if (!card) return;
            const tn = card.dataset.ctItem;
            const item = ctItems.find(x => x.tool_name === tn);
            if (!item) return;
            const act = btn.dataset.ctAct;
            if (act === 'edit') openCustomDrawer(item);
            else if (act === 'test') openCustomDrawer(item, true);
            else if (act === 'del') await deleteCustomTool(item);
        });

        // ---------- 抽屉 ----------
        function openCustomDrawer(item, focusTest) {
            ctEditing = item ? item.tool_name : null;
            ctEl('ctDrawerTitle').textContent = item ? '编辑自定义工具' : '新建自定义工具';
            ctEl('ctDrawerSub').textContent = item
                ? item.tool_name
                : '写一个 Python 函数，AI 即可调用它';

            ctEl('ctName').value = item ? (item.display_name || '') : '';
            ctEl('ctDesc').value = item ? (item.description || '') : '';
            ctEl('ctKeywords').value = item ? (item.keywords || []).join(', ') : '';
            ctEl('ctCode').value = item ? (item.code || '') : '';
            ctEl('ctPerm').value = item ? (item.permission || 'admin') : 'admin';
            ctEl('ctTimeout').value = item ? (item.timeout || 30) : 30;
            ctEl('ctEnabled').checked = item ? !!item.enabled : true;

            ctEl('ctTestArgs').value = '';
            ctEl('ctTestOut').style.display = 'none';
            ctEl('ctTestMeta').textContent = '';
            ctSetFoot('');
            ctEl('ctCodeStatus').textContent = '';
            ctEl('ctCodeStatus').className = 'ct-code-status';

            ctUpdateToolnameHint();
            ctUpdateCodeLines();
            ctEl('ctMask').classList.add('show');
            ctEl('ctDrawer').classList.add('show');

            if (item && item.code) {
                ctRenderParams(ctDeriveSchema(item.code));
            } else {
                ctEl('ctParamsBox').style.display = 'none';
            }
            // ★ 列表接口为了轻量**不返回 code**，必须再拉一次详情。
            //   否则从列表点「编辑」打开的是空编辑器（有 custom_tool_get 却没人调）。
            if (item && !item.code) ctLoadFullTool(item);

            setTimeout(() => {
                if (focusTest) ctEl('ctTestArgs').focus();
                else ctEl('ctName').focus();
            }, 260);
        }

        // 拉取单个工具的完整内容（含代码）并回填编辑器
        async function ctLoadFullTool(item) {
            if (ctPreview) {
                // 预览模式：示例数据本身就带 code
                if (item.code) {
                    ctEl('ctCode').value = item.code;
                    ctUpdateCodeLines();
                    ctRenderParams(ctDeriveSchema(item.code));
                }
                return;
            }
            ctEl('ctCodeStatus').textContent = '正在加载代码…';
            ctEl('ctCodeStatus').className = 'ct-code-status';
            try {
                const res = await ctGet('custom_tool_get', { tool_name: item.tool_name });
                if (!res || !res.success || !res.tool) throw new Error((res && res.error) || '加载失败');
                const t = res.tool;
                ctEl('ctCode').value = t.code || '';
                ctUpdateCodeLines();
                ctRenderParams(ctDeriveSchema(t.code || ''));
                ctEl('ctCodeStatus').textContent = '';
            } catch (e) {
                ctEl('ctCodeStatus').textContent = '✗ 加载代码失败：' + e.message;
                ctEl('ctCodeStatus').className = 'ct-code-status bad';
            }
        }

        function closeCustomDrawer() {
            ctEl('ctMask').classList.remove('show');
            ctEl('ctDrawer').classList.remove('show');
            ctEditing = null;
        }

        ctEl('ctMask').addEventListener('click', closeCustomDrawer);
        ctEl('ctCloseBtn').addEventListener('click', closeCustomDrawer);
        ctEl('ctCancelBtn').addEventListener('click', closeCustomDrawer);
        document.addEventListener('keydown', e => {
            if (e.key === 'Escape' && ctEl('ctDrawer').classList.contains('show')) closeCustomDrawer();
        });

        // ---------- 代码区 ----------
        function ctUpdateCodeLines() {
            const ta = ctEl('ctCode');
            const n = ta.value.split('\n').length;
            let s = '';
            for (let i = 1; i <= n; i++) s += i + '\n';
            const box = ctEl('ctCodeLines');
            box.textContent = s;
            box.scrollTop = ta.scrollTop;
        }

        // Tab 缩进 + 自动缩进（不拦截修饰键）
        ctEl('ctCode').addEventListener('keydown', e => {
            const ta = e.target;
            if (e.key === 'Tab' && !e.ctrlKey && !e.metaKey && !e.altKey) {
                e.preventDefault();
                const s = ta.selectionStart, en = ta.selectionEnd;
                if (s === en) {
                    ta.value = ta.value.slice(0, s) + '    ' + ta.value.slice(en);
                    ta.selectionStart = ta.selectionEnd = s + 4;
                } else {
                    // 多行：整块缩进 / 反缩进
                    const head = ta.value.slice(0, s);
                    const block = ta.value.slice(s, en);
                    const rest = ta.value.slice(en);
                    const ls = head.lastIndexOf('\n') + 1;
                    const pre = ta.value.slice(ls, s);
                    let lines = (pre + block).split('\n');
                    if (e.shiftKey) {
                        lines = lines.map(l => l.startsWith('    ') ? l.slice(4) : l.replace(/^\s{1,4}/, ''));
                    } else {
                        lines = lines.map(l => l.length || lines.length === 1 ? '    ' + l : l);
                    }
                    const nb = lines.join('\n');
                    ta.value = ta.value.slice(0, ls) + nb + rest;
                    ta.selectionStart = ls;
                    ta.selectionEnd = ls + nb.length;
                }
                ctUpdateCodeLines();
                ctScheduleIntrospect();
            } else if (e.key === 'Enter' && !e.ctrlKey && !e.metaKey) {
                const s = ta.selectionStart;
                const before = ta.value.slice(0, s);
                const line = before.slice(before.lastIndexOf('\n') + 1);
                const ind = (line.match(/^\s*/) || [''])[0];
                const extra = /[:\[({\\]\s*$/.test(line) ? '    ' : '';
                if (ind || extra) {
                    e.preventDefault();
                    const ins = '\n' + ind + extra;
                    ta.value = ta.value.slice(0, s) + ins + ta.value.slice(ta.selectionEnd);
                    ta.selectionStart = ta.selectionEnd = s + ins.length;
                    ctUpdateCodeLines();
                    ctScheduleIntrospect();
                }
            }
        });
        ctEl('ctCode').addEventListener('input', () => {
            ctUpdateCodeLines();
            ctScheduleIntrospect();
        });
        ctEl('ctCode').addEventListener('scroll', () => {
            ctEl('ctCodeLines').scrollTop = ctEl('ctCode').scrollTop;
        });

        ctEl('ctTplBtn').addEventListener('click', () => {
            const ta = ctEl('ctCode');
            if (ta.value.trim() && !confirm_soft()) return;
            ta.value = CT_CODE_TPL;
            ctUpdateCodeLines();
            ctRenderParams(ctDeriveSchema(ta.value));
        });
        function confirm_soft() { return true; }   // 模板覆盖不阻断，用户可 Ctrl+Z

        ctEl('ctIndentBtn').addEventListener('click', () => {
            const ta = ctEl('ctCode');
            // 简单的行尾空白清理 + Tab→空格（不动缩进结构，避免误伤）
            ta.value = ta.value.split('\n').map(l => l.replace(/[ \t]+$/, '').replace(/^\t+/, m => '    '.repeat(m.length))).join('\n');
            ctUpdateCodeLines();
            ctScheduleIntrospect();
        });

        ctEl('ctIntrospectBtn').addEventListener('click', () => ctIntrospectNow());

        function ctScheduleIntrospect() {
            clearTimeout(ctIntroTimer);
            ctIntroTimer = setTimeout(() => ctIntrospectNow(true), 700);
        }

        async function ctIntrospectNow(silent) {
            const code = ctEl('ctCode').value;
            const st = ctEl('ctCodeStatus');
            if (!code.trim()) {
                ctEl('ctParamsBox').style.display = 'none';
                st.textContent = ''; st.className = 'ct-code-status';
                return;
            }
            // 本地先算一版（即时反馈，不依赖后端）
            const local = ctDeriveSchema(code);
            ctRenderParams(local);
            if (local.error) {
                st.textContent = '✗ ' + local.error;
                st.className = 'ct-code-status bad';
            } else {
                st.textContent = '✓ 入口函数 ' + local.entry + '，' + local.params.length + ' 个参数';
                st.className = 'ct-code-status ok';
            }
            // 后端可用时再拿权威结果覆盖
            try {
                const res = await ctPost('custom_tool_introspect', {
                    code: code, entry: local.entry || 'main'
                });
                if (res && res.success && res.schema) {
                    ctRenderParams(res);
                    st.textContent = '✓ 入口函数 ' + (res.entry || 'main') + '，'
                        + ((res.params || []).length) + ' 个参数（已由后端校验）';
                    st.className = 'ct-code-status ok';
                }
            } catch (e) { /* 后端未就绪：保留本地结果 */ }
        }

        // 从 Python 代码推导参数表（本地近似实现，用于即时预览）
        function ctDeriveSchema(code) {
            const out = { entry: 'main', params: [], error: null };
            const fm = code.match(/^[ \t]*def[ \t]+(\w+)[ \t]*\(([\s\S]*?)\)[ \t]*(?:->[^:\n]*)?:/m);
            if (!fm) { out.error = '未找到函数定义（需要 def 开头）'; return out; }
            out.entry = fm[1];
            const raw = fm[2].replace(/\n/g, ' ').trim();
            // docstring 参数说明
            const doc = code.match(/^[ \t]*(?:def[^\n]*\n[ \t]*)?("""|''')([\s\S]*?)\1/m);
            const descMap = {};
            if (doc) {
                const body = doc[2];
                const am = body.match(/Args:[ \t]*\n([\s\S]*)/);
                if (am) {
                    for (const line of am[1].split('\n')) {
                        const mm = line.match(/^[ \t]*(\w+)[ \t]*\(([^)]*)\)[ \t]*:[ \t]*(.+)$/);
                        if (mm) descMap[mm[1]] = { type: mm[2].trim(), desc: mm[3].trim() };
                    }
                }
            }
            const TMAP = { str: 'string', int: 'integer', float: 'number', bool: 'boolean',
                           list: 'array', dict: 'object', string: 'string', integer: 'integer',
                           number: 'number', boolean: 'boolean', array: 'array', object: 'object' };
            if (raw) {
                for (let part of raw.split(',')) {
                    part = part.trim();
                    if (!part || part === 'self') continue;
                    const nm = part.match(/^(\w+)/);
                    if (!nm) continue;
                    const name = nm[1];
                    const hasDefault = /\s=\s/.test(part.replace(/^[^=]*:/, ':'));
                    const annM = part.match(/^\w+[ \t]*:[ \t]*([\w.\[\]]+)/);
                    const ann = annM ? annM[1].replace(/\[.*\]/, '') : '';
                    const d = descMap[name] || {};
                    const jt = TMAP[(d.type || ann || '').toLowerCase()] || 'string';
                    out.params.push({
                        name: name,
                        type: jt,
                        required: !hasDefault,
                        desc: d.desc || (ann ? '（类型注解：' + ann + '）' : '（未写说明，建议补充 Args: 段）')
                    });
                }
            }
            if (out.params.length === 0 && raw) {
                out.error = null;   // 无参数也合法
            }
            const missing = out.params.filter(p => !p.desc || p.desc.startsWith('（未写说明'));
            if (missing.length && !out.error) {
                out.warn = '有 ' + missing.length + ' 个参数没写 Args: 说明，AI 可能传错值';
            }
            return out;
        }

        function ctRenderParams(res) {
            const box = ctEl('ctParamsBox');
            const list = ctEl('ctParamsList');
            if (!res || (!res.params || !res.params.length)) {
                if (res && res.error) {
                    box.style.display = 'block';
                    list.innerHTML = '<div class="ct-param-row" style="color:var(--danger)">'
                        + escapeHtml(res.error) + '</div>';
                } else {
                    box.style.display = 'block';
                    list.innerHTML = '<div class="ct-param-row" style="color:var(--text-3)">该函数无参数，AI 调用时不需要传参</div>';
                }
                return;
            }
            box.style.display = 'block';
            let html = '';
            for (const p of res.params) {
                html += '<div class="ct-param-row">';
                html += '<span class="ct-param-name">' + escapeHtml(p.name) + '</span>';
                html += '<span class="ct-param-type">' + escapeHtml(p.type) + '</span>';
                html += p.required
                    ? '<span class="ct-param-req">必填</span>'
                    : '<span class="ct-param-opt">可选</span>';
                html += '<span class="ct-param-desc">' + escapeHtml(p.desc || '') + '</span>';
                html += '</div>';
            }
            if (res.warn) html += '<div class="ct-param-row" style="color:var(--warn)">⚠ ' + escapeHtml(res.warn) + '</div>';
            list.innerHTML = html;
        }

        // ---------- 注册名提示 ----------
        function ctUpdateToolnameHint() {
            const n = (ctEl('ctName').value || '').trim();
            const hint = ctEl('ctToolnameHint');
            if (!n) { hint.textContent = '注册名将在填写后生成'; return; }
            if (ctEditing) { hint.textContent = '注册名：' + ctEditing; return; }
            const ascii = /^[\x00-\x7F]*$/.test(n);
            let slug = ascii
                ? n.toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '')
                : '（中文将转拼音）';
            hint.textContent = '注册名：Wyc_custom_tool_' + (slug || 'xxx');
        }
        ctEl('ctName').addEventListener('input', ctUpdateToolnameHint);

        // ---------- 保存 ----------
        ctEl('ctSaveBtn').addEventListener('click', async () => {
            const name = (ctEl('ctName').value || '').trim();
            const desc = (ctEl('ctDesc').value || '').trim();
            const code = ctEl('ctCode').value;
            if (!name) { ctSetFoot('请填写名称', 'error'); ctEl('ctName').focus(); return; }
            if (!desc) { ctSetFoot('请填写描述（AI 靠它判断何时调用）', 'error'); ctEl('ctDesc').focus(); return; }
            if (!code.trim()) { ctSetFoot('请填写代码', 'error'); ctEl('ctCode').focus(); return; }

            const local = ctDeriveSchema(code);
            if (local.error) { ctSetFoot('代码有误：' + local.error, 'error'); return; }

            const payload = {
                tool_name: ctEditing,
                display_name: name,
                description: desc,
                keywords: (ctEl('ctKeywords').value || '').split(',').map(s => s.trim()).filter(Boolean),
                code: code,
                entry: local.entry,
                permission: ctEl('ctPerm').value,
                timeout: parseInt(ctEl('ctTimeout').value, 10) || 30,
                enabled: ctEl('ctEnabled').checked
            };

            if (ctPreview) {
                // 预览模式：仅本地演示，不写盘
                const item = Object.assign({ tool_name: payload.tool_name || ('Wyc_custom_tool_' + name), registered: payload.enabled }, payload);
                const i = ctItems.findIndex(x => x.tool_name === item.tool_name);
                if (i >= 0) ctItems[i] = item; else ctItems.push(item);
                renderCustomList(); ctUpdateStat(); closeCustomDrawer();
                ctShowStatus('【预览模式】未真正保存。接口接入后此处会写入 custom_tools.json', 'success');
                return;
            }

            ctSetFoot('保存中…');
            try {
                const res = await ctPost('custom_tool_save', { tool: payload });
                if (!res || !res.success) throw new Error((res && res.error) || '保存失败');
                closeCustomDrawer();
                ctShowStatus(res.message || '已保存并注册', 'success');
                loadCustomTools();
            } catch (e) {
                ctSetFoot(e.message, 'error');
            }
        });

        // ---------- 删除 ----------
        async function deleteCustomTool(item) {
            const ok = await askConfirm(
                '确定删除自定义工具「' + (item.display_name || item.tool_name) + '」？\n删除后 AI 将无法再调用它。',
                { title: '删除自定义工具' }
            );
            if (!ok) return;
            if (ctPreview) {
                ctItems = ctItems.filter(x => x.tool_name !== item.tool_name);
                renderCustomList(); ctUpdateStat();
                ctShowStatus('【预览模式】未真正删除', 'success');
                return;
            }
            try {
                const res = await ctPost('custom_tool_delete', { tool_name: item.tool_name });
                if (!res || !res.success) throw new Error((res && res.error) || '删除失败');
                ctShowStatus('已删除', 'success');
                loadCustomTools();
            } catch (e) {
                ctShowStatus('删除失败：' + e.message, 'error');
            }
        }

        // ---------- 试运行 ----------
        ctEl('ctTestBtn').addEventListener('click', async () => {
            const code = ctEl('ctCode').value;
            const out = ctEl('ctTestOut');
            const meta = ctEl('ctTestMeta');
            if (!code.trim()) { ctSetFoot('请先填写代码', 'error'); return; }
            let args = {};
            const rawArgs = (ctEl('ctTestArgs').value || '').trim();
            if (rawArgs) {
                try { args = JSON.parse(rawArgs); }
                catch (e) { ctSetFoot('参数不是合法 JSON', 'error'); return; }
            }
            const local = ctDeriveSchema(code);
            out.style.display = 'block';
            meta.textContent = '运行中…';

            if (ctPreview) {
                // 预览模式：模拟一次运行结果
                setTimeout(() => {
                    const missing = local.params.filter(p => p.required && !(p.name in args));
                    out.className = 'ct-run-out ' + (missing.length ? 'err' : 'ok');
                    out.innerHTML = '<div class="ct-run-meta">【预览模式】未真正执行 · 耗时 3ms</div>'
                        + (missing.length
                            ? escapeHtml('缺少必填参数：' + missing.map(p => p.name).join(', '))
                            : escapeHtml('{\n  "status": "success",\n  "message": "（预览模式）这里会显示真实执行结果"\n}'));
                    meta.textContent = '3ms · 预览模式';
                }, 320);
                return;
            }

            try {
                const res = await ctPost('custom_tool_test', {
                    tool_name: ctEditing, code: code, entry: local.entry, args: args
                });
                if (!res || !res.success) throw new Error((res && res.error) || '运行失败');
                const ok = res.status === 'success';
                out.className = 'ct-run-out ' + (ok ? 'ok' : 'err');
                let body = '';
                if (res.message) body += res.message;
                if (res.stderr) body += '\n\n[stderr]\n' + res.stderr;
                out.innerHTML = '<div class="ct-run-meta">耗时 ' + (res.ms || 0) + 'ms</div>' + escapeHtml(body);
                meta.textContent = (res.ms || 0) + 'ms';
            } catch (e) {
                out.className = 'ct-run-out err';
                out.textContent = e.message;
                meta.textContent = '';
            }
        });

        // ---------- 页面按钮 ----------
        ctEl('customRefreshBtn').addEventListener('click', loadCustomTools);
        ctEl('customFilter').addEventListener('input', renderCustomList);
        ctEl('customNewBtn').addEventListener('click', () => openCustomDrawer(null));

        // 「使用说明」里的复制提示词
        (function () {
            const btn = ctEl('ctGuideCopyBtn');
            const ok = ctEl('ctGuideCopyOk');
            const ta = ctEl('ctGuidePrompt');
            if (!btn || !ta) return;
            btn.addEventListener('click', async () => {
                let done = false;
                try {
                    // navigator.clipboard 在 iframe 里可能被沙箱拦，失败则降级
                    await navigator.clipboard.writeText(ta.value);
                    done = true;
                } catch (e) {
                    done = false;
                }
                if (!done) {
                    try {
                        ta.removeAttribute('readonly');
                        ta.select();
                        ta.setSelectionRange(0, ta.value.length);
                        done = document.execCommand('copy');
                        ta.setAttribute('readonly', 'readonly');
                    } catch (e) {
                        done = false;
                    }
                }
                if (ok) {
                    ok.textContent = done ? '已复制，去粘贴给 AI 吧' : '复制失败，请手动全选复制';
                    setTimeout(() => { ok.textContent = ''; }, 4000);
                }
            });
        })();

        // ==================== 初始化 ====================
        (async () => {
            if (!bridge) {
                showBridgeError('桥接 SDK 未加载，请刷新页面重试');
                return;
            }
            try { await loadConfig(); } catch (e) {
                console.warn('[QZoneTools] loadConfig 初始化失败:', e);
            }
        })();
