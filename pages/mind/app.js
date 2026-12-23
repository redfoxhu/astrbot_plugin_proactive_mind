/* 主动心智面板（v2：三类作业） */
(function () {
  "use strict";

  var view = { data: null, loadedAt: 0, timer: null, editingIntent: null };

  function getBridge() {
    return window.AstrBotPluginView || window.AstrBotPluginPage || null;
  }

  function sleep(ms) {
    return new Promise(function (resolve) {
      window.setTimeout(resolve, ms);
    });
  }

  async function waitForBridge(timeoutMs) {
    var deadline = Date.now() + (timeoutMs || 8000);
    while (Date.now() < deadline) {
      var bridge = getBridge();
      if (bridge) return bridge;
      await sleep(80);
    }
    return null;
  }

  function esc(value) {
    return String(value === null || value === undefined ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function unwrap(response) {
    if (response && response.status === "ok") return response.data || {};
    if (response && response.status === "error") throw new Error(response.message || "请求失败");
    return response || {};
  }

  async function apiGet(path, params) {
    var bridge = getBridge();
    if (!bridge) throw new Error("插件面板桥接不可用（请从插件详情页的「视图」入口打开）");
    return unwrap(await bridge.apiGet("page/" + path, params || {}));
  }

  async function apiPost(path, body) {
    var bridge = getBridge();
    if (!bridge) throw new Error("插件面板桥接不可用（请从插件详情页的「视图」入口打开）");
    return unwrap(await bridge.apiPost("page/" + path, body || {}));
  }

  function toast(message, isError) {
    var host = document.getElementById("toast");
    if (!host) return;
    var item = document.createElement("div");
    item.className = "item" + (isError ? " err" : "");
    item.textContent = message;
    host.appendChild(item);
    window.setTimeout(function () {
      item.remove();
    }, isError ? 6000 : 3000);
  }

  function pad(value) {
    return String(value).padStart(2, "0");
  }

  function toLocalInput(iso) {
    if (!iso) return "";
    var date = new Date(iso);
    if (isNaN(date.getTime())) return "";
    return (
      date.getFullYear() + "-" + pad(date.getMonth() + 1) + "-" + pad(date.getDate()) +
      "T" + pad(date.getHours()) + ":" + pad(date.getMinutes())
    );
  }

  function fromLocalInput(value) {
    if (!value) return "";
    var date = new Date(value);
    return isNaN(date.getTime()) ? "" : date.toISOString();
  }

  function formatTime(value) {
    if (!value) return "未安排";
    var date = new Date(value);
    if (isNaN(date.getTime())) return String(value);
    try {
      return date.toLocaleString("zh-CN", { hour12: false });
    } catch (error) {
      return date.toISOString();
    }
  }

  function humanCountdown(seconds) {
    if (seconds === null || seconds === undefined) return "未安排";
    var total = Math.max(0, Number(seconds) || 0);
    var day = Math.floor(total / 86400);
    var hour = Math.floor((total % 86400) / 3600);
    var minute = Math.floor((total % 3600) / 60);
    var second = total % 60;
    var parts = [];
    if (day) parts.push(day + " 天");
    if (hour) parts.push(hour + " 小时");
    if (minute) parts.push(minute + " 分");
    if (!day && !hour) parts.push(second + " 秒");
    return parts.join(" ");
  }

  function jobBadge(job, label) {
    if (!job) return "";
    if (job.paused) {
      var by = job.paused_by === "hobby" ? "爱好轮" : job.paused_by === "dialogue" ? "对话轮" : (job.paused_by || "另一条节奏");
      var rem = Number(job.paused_remaining != null ? job.paused_remaining : job.countdown) || 0;
      return (
        '<span class="badge warn">' + esc(label) + "：已暂停（等" + esc(by) +
        "执行完，剩余 " + esc(humanCountdown(rem)) + "）</span>"
      );
    }
    // 没有下次时间：不显示绿色节奏行（取消本次 / 已终止都静默）
    if (!job.next_at) return "";
    var target = Date.parse(job.next_at);   // 服务端给的是带时区 ISO
    if (!isFinite(target)) target = Date.now() + (Number(job.countdown) || 0) * 1000;
    return (
      '<span class="badge ok">' + label + "：" + esc(job.human) +
      '（还有 <span data-role="countdown" data-target="' + target + '">' +
      humanCountdown(job.countdown) + "</span>）</span>"
    );
  }

  function renderHeader(data) {
    var plugin = data.plugin || {};
    var runtime = data.runtime || {};
    document.getElementById("version").textContent = "v" + (plugin.version || "-");
    var enabled = document.getElementById("enabled-tag");
    enabled.textContent = plugin.enabled ? "已启用" : "已停用";
    enabled.style.color = plugin.enabled ? "var(--pm-ok)" : "var(--pm-warn)";
    var lm = document.getElementById("lm-tag");
    lm.textContent = "LivingMemory: " + (runtime.livingmemory ? "已连接" : "未连接");
    lm.style.color = runtime.livingmemory ? "var(--pm-ok)" : "var(--pm-warn)";
    document.getElementById("flow-tag").textContent =
      "流水 " + (runtime.window || "-") + " 条（" + (runtime.window_source || "config") + "）";
    document.getElementById("runtime").textContent = [
      "来源 " + (runtime.flow_source || "-"),
      "模型 " + (runtime.provider || "-"),
      "工具 " + (runtime.tool_count || 0),
      "用户消息：" + ((data.settings || {}).user_message_mode === "record_only" ? "记录模式（只回一条）" : ((data.settings || {}).user_message_mode || "-")),
      "服务器时间 " + (plugin.server_time_human || "-"),
    ].join(" · ");
  }

  function setValue(id, value) {
    var el = document.getElementById(id);
    if (el && document.activeElement !== el && value !== undefined && value !== null) {
      el.value = value;
    }
  }

  function renderGlobal(data) {
    var s = data.settings || {};
    setValue("cfg-random-min", s.random_min_minutes);
    setValue("cfg-random-max", s.random_max_minutes);
    setValue("cfg-hobby-min", s.hobby_min_interval_minutes);
    setValue("cfg-hobby-max", s.hobby_max_interval_minutes);
    setValue("cfg-hobby-mem", s.hobby_memory_count);
    setValue("cfg-hobby-flow", s.hobby_flow_count);
    setValue("cfg-cap", s.max_consecutive_wakes);
    setValue("cfg-flow-age", s.flow_max_age_hours);
    setValue("cfg-temp-max", s.temp_max_jobs);
    setValue("cfg-single", String(!!s.single_request));
    setValue("cfg-mem-mode", s.memory_mode || "tool");
    setValue("cfg-hobby-merge", String(!!s.merge_hobby_topic_into_dialogue));
    setValue("cfg-marker-strip", s.marker_strip_stage || "decorating_result");
    setValue("cfg-reply-fallback", String(!!s.reply_fallback_record));
    setValue("cfg-reply-fallback-delay", s.reply_fallback_delay_seconds);
  }

  function sourceBadge(from) {
    // 话题/计划来自哪里：标记 / 工具 / 面板
    var map = {
      marker: ["标记", "由她回复里的 [[pmind_next:…|话题]] 写入"],
      tool: ["工具", "由 pmind_schedule 写入"],
      hobby_marker: ["爱好轮合并", "爱好轮结尾的标记合并进对话话题"],
      panel: ["面板", "由面板写入"],
    };
    var hit = map[from];
    if (!hit) return "";
    return ' <span class="badge" title="' + esc(hit[1]) + '">来源：' + esc(hit[0]) + "</span>";
  }

  function renderDialogueTopic(session) {
    var dialogue = session.dialogue || {};
    var topic = dialogue.topic ? String(dialogue.topic) : "";
    var provisional = dialogue.provisional ? "（保底时间，等她回复后覆盖）" : "";
    var line = topic
      ? '<div class="meta">下次话题：' + esc(topic) + "（用户一说话即作废）" + sourceBadge(dialogue.topic_from) + "</div>"
      : '<div class="meta">下次话题：未留（下一轮自己发挥）</div>';
    if (provisional) line += '<div class="meta warn-text">' + esc(provisional) + "</div>";
    return line;
  }

  function renderJobBlock(session, kind, title, extraHtml) {
    var job = session[kind] || {};
    var hasNext = !!job.next_at || !!job.paused;
    // 对话：取消本次 / 终止节奏 两个按钮并存；没有下次时间时前一个变「重新启动」
    // 爱好：只留一个「取消节奏」，没有下次时间时变「重新启动」
    var cancelHtml = "";
    if (kind === "dialogue") {
      cancelHtml =
        (hasNext
          ? '<button class="ghost" data-action="skip-' + kind + '" title="只取消这一次；用户下次说话后会自动重排">仅取消本次</button>'
          : '<button class="primary" data-action="resume-' + kind + '" title="按兜底随机时间排下一次（不会立刻触发）">重新启动</button>') +
        '<button class="danger" data-action="cancel-' + kind + '" title="终止作业；用户消息也不会自动重排，需手动重新启动">终止节奏</button>';
    } else {
      cancelHtml = hasNext
        ? '<button class="danger" data-action="cancel-' + kind + '" title="取消爱好节奏；之后可手动重新启动">取消节奏</button>'
        : '<button class="primary" data-action="resume-' + kind + '" title="按兜底随机时间排下一次（不会立刻触发）">重新启动</button>';
    }
    return (
      '<div class="jobrow">' +
      '<div class="jobtitle">' + title + "</div>" +
      '<div class="jobbody">' +
      jobBadge(job, title) +
      extraHtml +
      "</div>" +
      '<div class="actions">' +
      '<input type="datetime-local" data-role="wake-input" data-kind="' + kind + '" value="' +
      esc(toLocalInput(job.next_at)) + '" />' +
      '<button data-action="set-' + kind + '">保存时间</button>' +
      cancelHtml +
      '<button class="ghost" data-action="run-' + kind + '" title="把下次时间提前到现在，其余与到点触发完全一致">' +
      (kind === "dialogue" ? "提前触发本轮" : "立即跑一次") +
      "</button>" +
      "</div></div>"
    );
  }

  function tempCountdown(item) {
    // 临时提醒的绿色倒计时：和对话/爱好一样走 tickCountdown 每秒刷新
    if (!item || !item.next_at) return "";
    var target = Date.parse(item.next_at);
    if (!isFinite(target)) return "";
    var left = Math.max(0, Math.floor((target - Date.now()) / 1000));
    return ' <span class="badge ok temp-cd">还有 <span data-role="countdown" data-target="' +
      target + '">' + humanCountdown(left) + "</span></span>";
  }

  function fmtSize(bytes) {
    var n = Number(bytes) || 0;
    if (n >= 1024 * 1024) return (n / 1024 / 1024).toFixed(1) + " MB";
    if (n >= 1024) return Math.round(n / 1024) + " KB";
    return n + " B";
  }

  function renderHobbyFiles(files) {
    var box = document.getElementById("hobby-files");
    if (!box) return;
    var rows = files || [];
    if (!rows.length) {
      box.innerHTML = '<div class="empty">还没有文件。拖进来后，她每轮爱好开始前会先读完再动手。</div>';
      return;
    }
    box.innerHTML =
      '<div class="hfile-head">' + rows.length + " 个文件（每轮爱好先读）</div>" +
      rows
        .map(function (f) {
          return (
            '<div class="hfile"><span class="hname">' + esc(f.name) + "</span>" +
            '<span class="muted">' + fmtSize(f.size) + " · " + esc(f.mtime || "") + "</span>" +
            '<button class="danger ghost" data-action="del-hobby-file" data-name="' + esc(f.name) +
            '">删除</button></div>'
          );
        })
        .join("");
  }

  function fileToPayload(file) {
    return new Promise(function (resolve, reject) {
      var reader = new FileReader();
      reader.onload = function () {
        resolve({ name: file.name, data: String(reader.result || "") });
      };
      reader.onerror = function () { reject(reader.error); };
      reader.readAsDataURL(file);
    });
  }

  async function uploadHobbyFiles(fileList) {
    var files = Array.prototype.slice.call(fileList || []);
    if (!files.length) return;
    var okCount = 0;
    var errors = [];
    for (var i = 0; i < files.length; i++) {
      try {
        var payload = await fileToPayload(files[i]);
        var res = await apiPost("hobby/upload", payload);
        if (res && res.files) renderHobbyFiles(res.files);
        okCount += 1;
      } catch (err) {
        errors.push(files[i].name + "：" + ((err && err.message) || err));
      }
    }
    if (errors.length) toast("部分文件没传上：" + errors.join("；"));
    else toast("已加入投喂区（" + okCount + " 个），下轮爱好会先读");
  }

  function bindHobbyDrop() {
    var zone = document.getElementById("hobby-drop");
    var input = document.getElementById("hobby-file-input");
    if (!zone || !input) return;
    if (zone.dataset.bound === "1") return;
    zone.dataset.bound = "1";

    zone.addEventListener("click", function () { input.click(); });
    input.addEventListener("change", function () {
      uploadHobbyFiles(input.files);
      input.value = "";
    });
    ["dragenter", "dragover"].forEach(function (name) {
      zone.addEventListener(name, function (ev) {
        ev.preventDefault();
        ev.stopPropagation();
        zone.classList.add("hover");
      });
    });
    ["dragleave", "drop"].forEach(function (name) {
      zone.addEventListener(name, function (ev) {
        ev.preventDefault();
        ev.stopPropagation();
        zone.classList.remove("hover");
      });
    });
    zone.addEventListener("drop", function (ev) {
      var dt = ev.dataTransfer;
      if (dt && dt.files && dt.files.length) uploadHobbyFiles(dt.files);
    });

    var list = document.getElementById("hobby-files");
    if (list && list.dataset.bound !== "1") {
      list.dataset.bound = "1";
      list.addEventListener("click", async function (ev) {
        var btn = ev.target.closest('[data-action="del-hobby-file"]');
        if (!btn) return;
        var name = btn.getAttribute("data-name") || "";
        if (!name) return;
        try {
          var res = await apiPost("hobby/file/delete", { name: name });
          if (res && res.files) renderHobbyFiles(res.files);
          toast("已删除：" + name);
        } catch (err) {
          toast("删除失败：" + ((err && err.message) || err));
        }
      });
    }
  }

  function pickLastMemories(data) {
    // last_memories 挂在 sessions[] 里（每个会话各一份），取时间最新的那个
    var best = null;
    var list = (data && data.sessions) || [];
    for (var i = 0; i < list.length; i++) {
      var mem = (list[i] && list[i].last_memories) || {};
      if (!mem.at) continue;
      if (!best || String(mem.at) > String(best.at)) {
        best = mem;
        best.__umo = list[i].umo || "";
      }
    }
    if (!best) {
      var top = (data && data.last_memories) || {};
      if (top.at) best = top;
    }
    return best || {};
  }

  function renderMemories(data) {
    var box = document.getElementById("memories");
    if (!box) return;
    var mem = pickLastMemories(data);
    var blocks = mem.blocks || [];
    // 内容没变就不重绘：20 秒一次的整页刷新会把 innerHTML 换掉，
    // 导致用户正在往下翻的记忆区被拽回顶部。
    var signature = blocks.length
      ? [mem.at, mem.count, mem.total_chars, blocks.join("\u0001").length, (mem.sources || []).join(",")].join("|")
      : "empty";
    if (box.dataset.signature === signature) return;
    box.dataset.signature = signature;
    if (!mem.at || !blocks.length) {
      box.innerHTML = '<div class="empty">还没有抓到记忆注入（最近一轮没有记忆，或没装记忆插件）。</div>';
      return;
    }
    var head =
      '<div class="meta">' + (mem.__umo ? "会话：" + esc(mem.__umo) + "　" : "") +
      "时间：" + esc(mem.at) + "　条数：" + esc(String(mem.count || blocks.length)) +
      "　字符：" + esc(String(mem.total_chars || "")) +
      (mem.sources && mem.sources.length ? "　来源位置：" + esc(mem.sources.join(" / ")) : "") +
      "</div>";
    var items = blocks
      .map(function (text, index) {
        return (
          '<div class="mem-item"><div class="mem-head">记忆块 #' + (index + 1) + "</div>" +
          '<pre class="mem-text">' + esc(text) + "</pre></div>"
        );
      })
      .join("");
    box.innerHTML = head + items;
  }

  function renderTemp(session) {
    var items = session.temp || [];
    // 每条临时提醒各有一个自己的时间输入框；有几条就有几个具体时间
    var list = items.length
      ? items
          .map(function (item) {
            return (
              '<div class="temp-item" data-temp="' + esc(item.id) + '">' +
              '<div class="meta"><b>' + esc(item.human || item.next_at || "") + "</b>" +
              tempCountdown(item) +
              "（" + esc(item.created_by || "-") + "）" + esc(item.note || "") + "</div>" +
              '<div class="actions">' +
              '<input type="datetime-local" data-role="temp-input" data-temp="' + esc(item.id) +
              '" value="' + esc(toLocalInput(item.next_at)) + '" />' +
              '<button data-action="set-temp" data-temp="' + esc(item.id) + '">保存时间</button>' +
              '<button class="danger" data-action="cancel-temp" data-temp="' + esc(item.id) + '">取消</button>' +
              "</div></div>"
            );
          })
          .join("")
      : '<div class="empty">当前没有临时提醒</div>';
    return (
      '<div class="jobrow"><div class="jobtitle">临时提醒（' + items.length + " 条）</div>" +
      '<div class="jobbody">' + list + "</div>" +
      '<div class="jobtitle" style="margin-top:8px">新增一条</div>' +
      '<div class="actions">' +
      '<input type="datetime-local" data-role="temp-when" />' +
      '<input type="text" data-role="temp-note" placeholder="到点要做什么" style="min-width:220px" />' +
      '<button data-action="add-temp">新增</button>' +
      "</div></div>"
    );
  }

  function renderHobbyIntent(session) {
    // 注意：视图 iframe 没有 allow-modals，window.prompt 会被静默拦掉，
    // 所以这里用页内 textarea 编辑。
    var hobby = session.hobby || {};
    var editing = view.editingIntent === session.umo;
    if (!editing) {
      var text = hobby.intent
        ? '<div class="meta">下轮计划：' + esc(hobby.intent) + "（已执行 " + (hobby.runs || 0) + " 轮）" + sourceBadge(hobby.intent_from) + "</div>"
        : '<div class="meta">下轮计划：未写（已执行 ' + (hobby.runs || 0) + " 轮）</div>";
      var fromLabel = hobby.watch_from === "plan" ? "来自计划" : hobby.watch_from === "panel" ? "来自面板" : "";
      var watch = hobby.watch_url
        ? '<div class="meta">目标视频：' + esc(hobby.watch_url) +
          (hobby.watch_part > 1 ? "（P" + hobby.watch_part + "）" : "") +
          (fromLabel ? "　[" + fromLabel + "]" : "") + "</div>"
        : '<div class="meta">目标视频：未设置（会从计划文本里自动抠 BV/链接）</div>';
      return (
        text +
        watch +
        '<div class="field"><span>目标视频链接（支持 b23.tv 短链）</span>' +
        '<input data-role="watch-url" type="text" style="width:100%" placeholder="https://b23.tv/xxxx 或 BV14x4y1s7v7" value="' +
        esc(hobby.watch_url || "") + '" /></div>' +
        '<div class="field"><span>分P（填 3 就是第 3 个P，留空=第1个P）</span>' +
        '<input data-role="watch-part" type="number" min="1" max="999" style="width:120px" value="' +
        esc(hobby.watch_part || "") + '" /></div>' +
        '<div class="actions">' +
        '<button class="ghost" data-action="edit-hobby-intent">改写爱好计划</button>' +
        '<button class="primary" data-action="save-hobby-watch">保存目标视频</button>' +
        "</div>"
      );
    }
    return (
      '<div class="field"><span>下轮计划（下一轮爱好周期会照着它做）</span>' +
      '<textarea data-role="intent-input" rows="4" style="width:100%">' +
      esc(hobby.intent || "") + "</textarea></div>" +
      '<div class="actions">' +
      '<button class="primary" data-action="save-hobby-intent">保存计划</button>' +
      '<button class="ghost" data-action="cancel-hobby-intent">取消</button>' +
      "</div>"
    );
  }

  function renderHobbyContext(session) {
    // 爱好轮注入给她的两块上下文：上一轮执行 + 爱好记忆（只读展示）
    var last = session.hobby_last;
    var lastHtml = '<div class="meta">■ 上一轮爱好：暂无记录</div>';
    if (last) {
      var steps = (last.steps || []).map(function (step) {
        var args = step.args && typeof step.args === "object"
          ? Object.keys(step.args).map(function (k) { return k + "=" + step.args[k]; }).join(", ")
          : "";
        return '<div class="meta">· ' + esc(step.tool) + (args ? "(" + esc(args.slice(0, 120)) + ")" : "") +
          " " + (step.ok ? "成功" : "失败（" + esc(step.error || "") + "）") +
          (step.result ? "｜" + esc(String(step.result).split("\n")[0].slice(0, 90)) : "") + "</div>";
      }).join("");
      lastHtml =
        '<div class="meta"><b>■ 上一轮爱好</b>（' + esc(last.human || "") + "｜" + esc(last.trigger || "") + " 触发）</div>" +
        (steps || '<div class="meta">· （这轮没有调用工具）</div>') +
        (last.message ? '<div class="meta">结论：' + esc(last.message.slice(0, 200)) + "</div>" : "") +
        (last.memory ? '<div class="meta">记录：' + esc(last.memory.slice(0, 300)) + "</div>" : "");
    }
    var memories = session.hobby_memories || [];
    var memHtml = memories.length
      ? '<details><summary class="meta">■ 爱好记忆（' + memories.length + " 条，点开查看）</summary>" +
        memories.map(function (item) {
          return '<div class="meta">- [' + esc((item.at || "").slice(0, 16)) + "] " + esc(item.text || "") + "</div>";
        }).join("") + "</details>"
      : '<div class="meta">■ 爱好记忆：暂无</div>';
    return lastHtml + memHtml;
  }


  function fillBiliCookies(data) {
    // 把当前配置里的 cookie 填进输入框（正在编辑的框不动）
    var sessions = (data && data.sessions) || [];
    var cookies = (sessions[0] && sessions[0].bili_cookies) || {};
    var ids = {
      sessdata: "bili-sessdata",
      bili_jct: "bili-bili_jct",
      buvid3: "bili-buvid3",
      dedeuserid: "bili-dedeuserid",
      ac_time_value: "bili-ac_time_value",
    };
    Object.keys(ids).forEach(function (key) {
      var box = document.getElementById(ids[key]);
      if (!box) return;
      if (document.activeElement === box) return;
      var value = cookies[key] || "";
      box.value = value;
      box.placeholder = value ? "" : "未配置";
    });
    var host = document.getElementById("bili-cookie-summary");
    if (host) {
      var parts = [];
      Object.keys(ids).forEach(function (key) {
        var value = cookies[key] || "";
        parts.push(key + (value ? "（已填 " + value.length + " 字）" : "（空）"));
      });
      host.textContent = "当前配置：" + parts.join("　");
    }
  }

  function paintBiliAuth(data) {
    var host = document.getElementById("bili-auth");
    if (!host) return;
    // bili_auth 挂在每个会话上（登录态是所有会话共用的，取第一个即可）
    var sessions = (data && data.sessions) || [];
    var st = (sessions[0] && sessions[0].bili_auth) || (data && data.bili_auth) || {};
    if (!st.checked_at) {
      host.className = "meta";
      host.textContent = "B站登录：还没检查过";
      return;
    }
    if (st.ok) {
      host.className = "meta";
      host.textContent = "B站登录：正常（" + st.checked_at + "）" + (st.refreshed ? "　已自动续期" : "");
    } else {
      host.className = "meta warn-text";
      host.textContent = "B站登录：失效——" + (st.error || "未知原因") + "（视频只能 480p）";
    }
  }


  function bindBiliSave() {
    var btn = document.getElementById("btn-bili-save");
    var peek = document.getElementById("btn-bili-parse");
    if (!btn) return;

    function collect() {
      var ids = {
        sessdata: "bili-sessdata",
        bili_jct: "bili-bili_jct",
        buvid3: "bili-buvid3",
        dedeuserid: "bili-dedeuserid",
        ac_time_value: "bili-ac_time_value",
      };
      var sessions = (view.data && view.data.sessions) || [];
      var payload = { umo: (sessions[0] && sessions[0].umo) || "" };
      var raw = document.getElementById("bili-cookie-raw");
      if (raw && raw.value.trim()) payload.cookie = raw.value.trim();
      Object.keys(ids).forEach(function (key) {
        var box = document.getElementById(ids[key]);
        if (box && box.value.trim()) payload[key] = box.value.trim();
      });
      return payload;
    }

    if (peek) {
      peek.addEventListener("click", async function () {
        var payload = collect();
        if (!payload.cookie && !payload.sessdata) {
          toast("先在文本框里粘贴 cookie", true);
          return;
        }
        try {
          var res = await apiPost("bili/parse", payload);
          var got = (res && res.recognized) || [];
          var miss = (res && res.missing) || [];
          toast(
            "识别到 " + got.length + " 个字段：" + (got.join("、") || "无") +
              (miss.length ? "；还缺：" + miss.join("、") : ""),
            miss.length > 0
          );
        } catch (error) {
          toast(error.message, true);
        }
      });
    }

    btn.addEventListener("click", async function () {
      var payload = collect();
      if (!payload.cookie && Object.keys(payload).length <= 1) {
        toast("先粘贴整条 Cookie，或至少填一个字段", true);
        return;
      }
      try {
        var res = await apiPost("bili/cookies", payload);
        var st = (res && res.status) || {};
        if (st.ok) {
          toast("cookie 已保存，登录正常");
        } else {
          var miss = (st.missing || []).filter(Boolean);
          toast(
            "已写入，但登录仍失败：" + (st.error || "未知") +
              (miss.length ? "（缺 " + miss.join("、") + "）" : ""),
            true
          );
        }
        if (res && res.saved) {
          ["bili-sessdata", "bili-bili_jct", "bili-buvid3", "bili-dedeuserid", "bili-ac_time_value"].forEach(function (id) {
            var box = document.getElementById(id);
            if (box) box.value = "";
          });
          var raw = document.getElementById("bili-cookie-raw");
          if (raw) raw.value = "";
        }
        await load();
      } catch (error) {
        toast(error.message, true);
      }
    });
  }

  function bindBiliCheck() {
    var btn = document.getElementById("btn-bili-check");
    if (!btn) return;
    btn.addEventListener("click", function () {
      apiPost("bili/check", {})
        .then(function () { toast("已检查 B站登录"); return load(); })
        .catch(function (err) { toast(err.message, true); });
    });
  }

  function renderBiliAuth(data) {
    // B站登录态：失效时提醒“视频只能 480p”
    var st = (data && data.bili_auth) || {};
    if (!st || !st.checked_at) {
      return '<div class="meta">B站登录：还没检查过（每 ' +
        ((data && data.settings && data.settings.bili_auth_interval_hours) || 12) + ' 小时自动查一次）</div>' +
        '<div class="actions"><button class="ghost" data-action="bili-check">立即检查</button></div>';
    }
    var ok = !!st.ok;
    var line = ok
      ? '<div class="meta">B站登录：正常（' + esc(st.checked_at) + '）' + (st.refreshed ? "　已自动续期" : "") + '</div>'
      : '<div class="meta warn-text">B站登录：失效——' + esc(st.error || "未知原因") +
        '（视频只能拿到 480p，需要重新扫码/贴 cookie）</div>';
    var miss = (st.missing || []).filter(Boolean);
    if (!ok && miss.length) {
      line += '<div class="meta">缺字段：' + esc(miss.join("、")) + '</div>';
    }
    return line + '<div class="actions"><button class="ghost" data-action="bili-check">立即检查</button></div>';
  }

  function renderWorkspace(session) {
    // 她生成的文件（工作区产物）：路径 + 最近文件列表
    var ws = session.workspace || {};
    if (!ws.path) return '<div class="meta">工作区：读不到路径</div>';
    if (!ws.exists) {
      return '<div class="meta">工作区：<code>' + esc(ws.path) + "</code>（还没生成过文件）</div>";
    }
    var files = (ws.files || []).map(function (file) {
      return (
        '<div class="meta">· ' + esc(file.name) + "　" + file.kb + " KB　" + esc(file.mtime || "") + "</div>"
      );
    }).join("");
    return (
      '<div class="meta">路径：<code>' + esc(ws.path) + "</code>　共 " +
      (ws.count || 0) + " 个文件 / " + (ws.total_mb || 0) + " MB</div>" +
      (files || '<div class="meta">（没有文件）</div>') +
      ((ws.count || 0) > (ws.files || []).length
        ? '<div class="meta">（只显示最近 ' + (ws.files || []).length + " 个）</div>"
        : "")
    );
  }

  function renderSession(session, settings) {
    var stale = session.last_sent || {};
    var lastSent = stale.message
      ? '<div class="quote">' + esc(stale.message) + "</div>"
      : '<div class="empty">还没有主动说过话</div>';
    var staleNote = stale.stale
      ? '<div class="meta warn-text">很久没主动说过话了（' + esc(stale.human) + "）</div>"
      : '<div class="meta">上次主动：' + esc(stale.human || "无") + "</div>";
    var lastDialogue = session.last_dialogue
      ? '<div class="quote">' + esc((session.last_dialogue.sender || session.last_dialogue.role) + "：" +
          session.last_dialogue.text) + "</div>"
      : '<div class="empty">读不到最近对话</div>';

    return (
      '<div class="card" data-umo="' + esc(session.umo) + '">' +
      '<div class="card-head"><span class="umo">' + esc(session.umo) + "</span>" +
      '<span class="badge">' + esc(session.platform || "-") + "</span>" +
      '<span class="badge' + (settings.max_consecutive_wakes !== -1 && session.silent_wake_count > settings.max_consecutive_wakes ? " danger" : "") + '">连续 ' +
      session.silent_wake_count + " / " + (settings.max_consecutive_wakes === -1 ? "∞" : settings.max_consecutive_wakes) +
      "</span></div>" +
      renderJobBlock(session, "dialogue", "对话节奏", renderDialogueTopic(session)) +
      renderJobBlock(session, "hobby", "爱好节奏", renderHobbyIntent(session)) +
      renderTemp(session) +
      '<div class="jobrow"><div class="jobtitle">爱好轮上下文</div><div class="jobbody">' +
      renderHobbyContext(session) +
      "</div></div>" +
      '<div class="jobrow"><div class="jobtitle">上下文</div><div class="jobbody">' +
      staleNote + lastSent +
      '<div class="meta">最近一条对话</div>' + lastDialogue +
      "</div></div>" +
      '<div class="actions">' +
      '<button class="ghost" data-action="reset-count">清零计数</button>' +
      '<button class="ghost" data-action="reset-hobby-runs">轮数归零</button>' +
      "</div></div>"
    );
  }

  function renderSdHistory(items) {
    var host = document.getElementById("sd-history");
    if (!host) return;
    if (!items || !items.length) {
      host.innerHTML = '<div class="empty">还没有生图记录（成功/失败都会记）</div>';
      return;
    }
    host.innerHTML = items
      .map(function (it, i) {
        var ok = it.ok !== false;
        var badge = ok ? '<span class="badge ok">成功</span>' : '<span class="badge fail">失败</span>';
        var head =
          '<div class="sd-head">' + badge +
          '<span class="meta">' + esc(it.at || "-") + "</span>" +
          '<span class="meta">' + esc((it.width || "?") + "×" + (it.height || "?")) + "</span>" +
          '<span class="meta">steps ' + esc(String(it.steps || "?")) + "</span>" +
          '<span class="meta">cfg ' + esc(String(it.cfg || "?")) + "</span>" +
          '<span class="meta">' + esc(it.sampler || "-") + "</span>" +
          (ok ? '<span class="meta">seed ' + esc(String(it.seed || "-")) + "</span>"
              : '<span class="meta">' + esc(it.error || "错误") + "</span>") +
          "</div>";
        var prompt = '<div class="sd-prompt">' + esc(it.prompt || "") + "</div>";
        var neg = it.negative_prompt
          ? '<div class="sd-prompt" style="opacity:.75">negative: ' + esc(it.negative_prompt) + "</div>"
          : "";
        return '<div class="sd-item">' + head + prompt + neg + "</div>";
      })
      .join("");
    var fold = document.getElementById("fold-sd-history");
    if (fold && items.length === 1) fold.open = true;
  }

  function renderWorkspaceFold(sessions) {
    var host = document.getElementById("workspace");
    if (!host) return;
    if (!sessions || !sessions.length) {
      host.innerHTML = '<div class="empty">还没有会话记录</div>';
      return;
    }
    host.innerHTML = sessions
      .map(function (session) {
        return (
          '<div class="sd-item"><div class="sd-head"><span class="umo">' +
          esc(session.umo || "-") + "</span></div>" +
          renderWorkspace(session) +
          "</div>"
        );
      })
      .join("");
  }

  function renderSessions(data) {
    var host = document.getElementById("sessions");
    var sessions = data.sessions || [];
    if (!sessions.length) {
      host.innerHTML = '<div class="empty">还没有会话记录。</div>';
      return;
    }
    renderSdHistory(data.sd_recent || []);
    renderWorkspaceFold(sessions);
    host.innerHTML = sessions
      .map(function (session) {
        return renderSession(session, data.settings || {});
      })
      .join("");
  }

  function traceHtml(trace) {
    var kindLabel = { dialogue: "对话", hobby: "爱好", temp: "临时" }[trace.kind] || trace.kind || "-";
    var kindClass = { dialogue: "kind-dialogue", hobby: "kind-hobby", temp: "kind-temp" }[trace.kind] || "kind-other";
    var actBadge = trace.act === true
      ? '<span class="badge ok">行动</span>'
      : trace.act === false
      ? '<span class="badge">不打扰</span>'
      : '<span class="badge warn">未判断</span>';
    var sentBadge = trace.message_sent
      ? '<span class="badge ok">' + (trace.message_source === "main_agent" ? "主 Agent 已回复" : "已发送") + "</span>"
      : '<span class="badge">未发送</span>';
    var stats = trace.context_stats || {};
    var statsBadge = stats.requests
      ? '<span class="badge">请求 ' + stats.requests + " 次 · 人格 " + (stats.persona_units || 0) +
        " · 流水 " + (stats.flow_units || 0) + "</span>"
      : "";
    var repeatBadge = trace.looks_repeated
      ? '<span class="badge warn" title="相似度 ' + (trace.reason_similarity || "") + '">疑似复读</span>'
      : "";
    var srcBadge =
      trace.next_from === "cancelled"
        ? '<span class="badge danger">作业已终止（未排程）</span>'
        : trace.next_from === "reply_marker"
        ? '<span class="badge ok">用她的标记</span>'
        : trace.next_from === "reply_marker_think"
        ? '<span class="badge ok">用思考块里的标记</span>'
        : trace.next_from === "tool"
        ? '<span class="badge ok">用工具设置</span>'
        : trace.next_from === "random_fallback"
        ? '<span class="badge">随机兜底</span>'
        : "";
    var steps = (trace.steps || []).map(function (step) {
      var argText = "";
      if (step.args && typeof step.args === "object") {
        var parts = Object.keys(step.args).map(function (key) {
          return key + "=" + step.args[key];
        });
        if (parts.length) {
          argText = ' <span class="meta-inline">(' + esc(parts.join(", ").slice(0, 220)) + ")</span>";
        }
      }
      return '<div class="meta">· ' + esc(step.tool) + argText + " " + (step.ok ? "成功" : "失败（" + esc(step.error || "") + "）");
    }).join("");
    var notes = (trace.warnings || []).concat(trace.errors || []);
    var detail = notes.length
      ? "<details><summary>告警 / 错误（" + notes.length + "）</summary><div class=\"meta\">" +
        notes.map(esc).join("<br>") + "</div></details>"
      : "";
    return (
      '<div class="trace trace-inline"><div class="meta">' +
      esc(formatTime(trace.started_at)) + ' · <span class="trace-kind ' + kindClass + '">' + esc(kindLabel) + "</span> · " + esc(trace.trigger || "-") +
      " · 流水 " + (trace.flow_count || 0) + " 条" +
      (trace.memory_count ? " · 记忆 " + trace.memory_count + " 条" : "") +
      "</div><div>" + actBadge + " " + sentBadge + " " + statsBadge + " " + repeatBadge + srcBadge +
      (trace.schedule_fallback && trace.next_from !== "cancelled" ? ' <span class="badge warn">随机兜底</span>' : "") +
      (trace.schedule_blocked ? ' <span class="badge danger">' + esc(trace.schedule_blocked) + "</span>" : "") +
      "</div>" +
      (trace.reason ? '<div class="quote">判断：' + esc(trace.reason) + "</div>" : "") +
      (trace.thought ? '<div class="quote">想法：' + esc(trace.thought) + "</div>" : "") +
      steps +
      detail + "</div>"
    );
  }

  function tickCountdown() {
    // 每秒按 data-target 重算，不用等下一次 load（原来 20 秒才跳一次）
    var nodes = document.querySelectorAll('[data-role="countdown"]');
    for (var i = 0; i < nodes.length; i++) {
      var node = nodes[i];
      var target = Number(node.getAttribute("data-target"));
      if (!isFinite(target)) continue;
      var left = Math.max(0, Math.floor((target - Date.now()) / 1000));
      node.textContent = humanCountdown(left);
    }
  }

  /* ---------------- 平台流水（可编辑，与 AstrBot 当前对话同步） ---------------- */
  view.flow = { loaded: false, dirty: false, umo: "", cid: "", title: "", items: [], signature: "" };
  view.traces = [];
  view.ui = view.ui || {};
  view.ui.flowOrder = "asc";          // asc 正序 / desc 倒序
  view.ui.collapsedUser = false;
  view.ui.collapsedAssistant = false;
  view.ui.collapsedTools = false;
  var FLOW_ROLES = ["user", "assistant", "tool"];

  function flowRoleLabel(role) {
    return { user: "用户", assistant: "助手（她）", tool: "工具结果" }[role] || role || "?";
  }

  function normalizeFlowRole(value) {
    var v = String(value || "").trim().toLowerCase();
    if (["user", "用户", "我", "主人", "human", "小胡子"].indexOf(v) >= 0) return "user";
    if (["assistant", "助手", "她", "ai", "bot", "model", "鲸鲸", "潜鲸鲸"].indexOf(v) >= 0) return "assistant";
    if (["tool", "工具"].indexOf(v) >= 0) return "tool";
    return "";
  }

  function flowSignature(items) {
    return (items || [])
      .map(function (m) {
        return (m.role || "") + "\u0002" + String(m.text || "") +
          "\u0002" + (typeof m.hidx === "number" ? m.hidx : "") +
          "\u0002" + String(m.think || "") + "\u0002" + (m.think_in_db ? "1" : "0");
      })
      .join("\u0001");
  }

  function flowContentToText(content) {
    if (typeof content === "string") return content;
    if (!Array.isArray(content)) return "";
    return content
      .map(function (part) {
        if (typeof part === "string") return part;
        if (!part || typeof part !== "object") return "";
        if (part.type === "text" || part.type === "input_text" || part.type === "output_text") return part.text || "";
        if (part.type === "image" || part.type === "image_url" || part.type === "input_image") return "[图片]";
        return part.text || "";
      })
      .join("");
  }

  /* 解析投喂文本：支持 JSON / conversations.db rows（id|session|role|content|...） / "user: 内容" 或纯文本 */
  function parseFlowInput(raw) {
    var text = String(raw || "").replace(/\r\n?/g, "\n").trim();
    if (!text) return [];

    // 1) JSON（数组 / {messages:[...]} / 单条）
    try {
      var parsed = JSON.parse(text);
      var arr = Array.isArray(parsed)
        ? parsed
        : (parsed && Array.isArray(parsed.messages) ? parsed.messages : (parsed && typeof parsed === "object" ? [parsed] : null));
      if (arr && arr.length) {
        var outJson = [];
        arr.forEach(function (m) {
          if (!m || typeof m !== "object") return;
          var role = normalizeFlowRole(m.role || m.type || "user") || "user";
          var body = m.text !== undefined ? m.text : m.content;
          var t = flowContentToText(body);
          if (t === "" && typeof body === "string") t = body;
          if (String(t).trim()) outJson.push({ role: role, text: String(t) });
        });
        if (outJson.length) return outJson;
      }
    } catch (e) { /* 不是 JSON，继续 */ }

    // 1b) conversations.db messages 的 TSV 导出（制表符分隔、content 含多行）
    var lines = text.split("\n");
    var tsvStarts = [];
    for (var ti = 0; ti < lines.length; ti++) {
      if (/^\d+\t/.test(lines[ti])) tsvStarts.push(ti);
    }
    if (tsvStarts.length && tsvStarts[0] === 0) {
      var outTsv = [];
      for (var t = 0; t < tsvStarts.length; t++) {
        var ta = tsvStarts[t];
        var tb = t + 1 < tsvStarts.length ? tsvStarts[t + 1] : lines.length;
        var recText = lines.slice(ta, tb).join("\n").replace(/\s+$/, "");
        var head = /^(\d+)\t([^\t]*)\t([^\t]*)\t/.exec(recText);
        if (!head) continue;
        var tail = /\t([^\t]*)\t([^\t]*)\t([^\t]*)\t([^\t]*)\t([\d.]+)\t(\{[^\n]*\})\s*$/.exec(recText);
        if (!tail) continue;
        var body = recText.slice(head[0].length, tail.index);
        var role = normalizeFlowRole(head[3]) || (head[3] === "system" ? "" : "user");
        if (!role) continue;
        if (role === "user" && !/<system_reminder>/.test(body)) {
          // 用尾部 timestamp（epoch 秒）合成平台那条时间提醒
          var reminder = flowReminderFromTs(tail[5]);
          if (reminder) body = body.replace(/\s+$/, "") + reminder;
        }
        if (String(body).trim()) outTsv.push({ role: role, text: body });
      }
      if (outTsv.length) return outTsv;
    }

    // 2) conversations.db messages 表的行（sqlite3 默认 | 分隔；content 里的换行会跟着记录）
    var lines = text.split("\n");
    var starts = [];
    for (var i = 0; i < lines.length; i++) {
      if (/^\s*\d+\s*\|/.test(lines[i])) starts.push(i);
    }
    if (starts.length && starts[0] === 0) {
      var records = [];
      for (var r = 0; r < starts.length; r++) {
        var s0 = starts[r];
        var e0 = r + 1 < starts.length ? starts[r + 1] : lines.length;
        records.push(lines.slice(s0, e0).join("\n"));
      }
      var outDb = [];
      records.forEach(function (rec) {
        var parts = rec.split("|");
        if (parts.length < 4) return;
        var roleRaw = String(parts[2] || "").replace(/^["'\s]+|["'\s]+$/g, "");
        var role = normalizeFlowRole(roleRaw) || (roleRaw === "system" ? "" : "user");
        if (!role) return;
        var content;
        if (parts.length >= 10) {
          // id|session|role|content|sender_id|sender_name|group_id|platform|timestamp|metadata
          content = parts.slice(3, parts.length - 6).join("|");
        } else {
          content = parts.slice(3).join("|");
        }
        content = String(content || "").trim();
        if (content) outDb.push({ role: role, text: content });
      });
      if (outDb.length) return outDb;
    }

    // 3) "user: ..." / "她：..." 行；无前缀则每行一条用户消息，续行归到上一条
    var out = [];
    lines.forEach(function (line) {
      var m = /^\s*(user|assistant|tool|用户|我|主人|她|助手|ai|bot)\s*[:：]\s*(.*)$/i.exec(line);
      if (m) {
        out.push({ role: normalizeFlowRole(m[1]) || "user", text: m[2] });
      } else if (out.length) {
        out[out.length - 1].text += "\n" + line;
      } else if (line.trim()) {
        out.push({ role: "user", text: line });
      }
    });
    return out.filter(function (m) { return String(m.text || "").trim(); });
  }

  function flowReminderFromTs(ts) {
    var seconds = Number(ts);
    if (!isFinite(seconds) || seconds <= 0) return "";
    // 固定按 Asia/Shanghai（UTC+8，无夏令时）格式化，与平台注入的格式一致
    var d = new Date(seconds * 1000 + 8 * 3600 * 1000);
    var y = d.getUTCFullYear();
    var mo = pad(d.getUTCMonth() + 1);
    var da = pad(d.getUTCDate());
    var hh = pad(d.getUTCHours());
    var mi = pad(d.getUTCMinutes());
    var week = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"][d.getUTCDay()];
    return (
      "<system_reminder>Current datetime: " +
      y + "-" + mo + "-" + da + " " + hh + ":" + mi +
      " (CST), Weekday: " + week + "</system_reminder>"
    );
  }

  function normFlowText(value) {
    return String(value || "")
      .replace(/\[\[pmind_next:[^\]]*\]\]/g, "")
      .replace(/\[MSG_ID:[^\]]*\]/g, "")
      .replace(/[^\w\u4e00-\u9fff]+/g, "");
  }

  function bigramDice(a, b) {
    if (!a || !b) return 0;
    if (a === b) return 1;
    if (a.length < 2 || b.length < 2) return 0;
    var map = new Map();
    for (var i = 0; i < a.length - 1; i++) {
      var g = a.slice(i, i + 2);
      map.set(g, (map.get(g) || 0) + 1);
    }
    var hit = 0;
    for (var j = 0; j < b.length - 1; j++) {
      var g2 = b.slice(j, j + 2);
      var c = map.get(g2) || 0;
      if (c > 0) { hit++; map.set(g2, c - 1); }
    }
    return (2 * hit) / (a.length - 1 + (b.length - 1));
  }

  /* 把决策轨迹合并进平台流水的对应位置：按 trace.message 与 assistant 消息正文匹配；
     匹配不上的（例如没有回复的兜底记录）按时间插到最近的锚点消息后面。
     助手消息同一轮用到的工具（空正文的 assistant 占位 + 随后的 tool 结果）并入该条助手消息。 */
  function buildFlowNodes() {
    var items = view.flow.items || [];
    var traces = view.traces || [];
    var nodes = [];
    var pendingTools = [];

    function attachPending(node) {
      if (pendingTools.length && node) {
        node.tools = pendingTools.slice();
      }
      pendingTools = [];
    }

    items.forEach(function (m, i) {
      var role = normalizeFlowRole(m.role) || "user";
      var text = String(m.text || "");
      if (role === "tool") {
        pendingTools.push({ index: i, text: text });
        return;
      }
      if (role === "assistant" && !text.trim()) {
        // 工具调用轮的空正文占位：算作工具组的一部分（保留 index 便于删除时一并删），不单独显示
        pendingTools.push({ index: i, text: "", placeholder: true });
        return;
      }
      var node = {
        kind: "msg",
        index: i,
        role: role,
        text: text,
        traces: [],
        tools: [],
        time: 0,
      };
      if (pendingTools.length) {
        if (role === "assistant") attachPending(node);
        else if (nodes.length) nodes[nodes.length - 1].tools = (nodes[nodes.length - 1].tools || []).concat(pendingTools), pendingTools = [];
        else attachPending(node);
      }
      nodes.push(node);
    });
    if (pendingTools.length) {
      if (nodes.length) nodes[nodes.length - 1].tools = (nodes[nodes.length - 1].tools || []).concat(pendingTools);
    }

    var stray = [];
    traces.forEach(function (trace) {
      var tText = normFlowText(trace.message || "");
      var tTime = Date.parse(trace.started_at || "") || 0;
      var bestIdx = -1;
      var bestScore = 0;
      if (tText) {
        for (var i = 0; i < items.length; i++) {
          if (normalizeFlowRole(items[i].role) !== "assistant") continue;
          var mText = normFlowText(items[i].text);
          if (!mText) continue;
          var score;
          if (mText === tText) score = 2;
          else if (mText.length >= 16 && tText.length >= 16 &&
            (mText.indexOf(tText) >= 0 || tText.indexOf(mText) >= 0)) score = 1.5;
          else score = bigramDice(mText, tText);
          if (score > bestScore) { bestScore = score; bestIdx = i; }
        }
      }
      var target = null;
      if (bestIdx >= 0 && bestScore >= 0.8) {
        for (var n = 0; n < nodes.length; n++) {
          if (nodes[n].index === bestIdx) { target = nodes[n]; break; }
        }
      }
      if (target) {
        target.traces.push(trace);
        if (tTime && (!target.time || tTime < target.time)) target.time = tTime;
      } else {
        stray.push({ kind: "trace", trace: trace, time: tTime });
      }
    });
    if (!stray.length) return nodes;
    var anchored = nodes.some(function (n) { return n.time > 0; });
    stray.sort(function (a, b) { return (a.time || 0) - (b.time || 0); });
    var loose = [];
    stray.forEach(function (st) {
      var pos = nodes.length;
      if (anchored && st.time) {
        pos = 0;
        for (var i = 0; i < nodes.length; i++) {
          if (nodes[i].time && nodes[i].time <= st.time) pos = i + 1;
        }
      }
      // 悬空轨迹不再单独堆一条：绑到它所在位置之后最近的一条用户消息；
      // 如果后面没有用户消息，就绑到最后一条用户消息。删用户消息时随节点一起删 traces。
      var target = null;
      for (var j = pos; j < nodes.length; j++) {
        if (nodes[j].kind === "msg" && nodes[j].role === "user") { target = nodes[j]; break; }
      }
      if (!target) {
        for (var k = nodes.length - 1; k >= 0; k--) {
          if (nodes[k].kind === "msg" && nodes[k].role === "user") { target = nodes[k]; break; }
        }
      }
      if (target) target.traces.push(st.trace);
      else loose.push(st);
    });
    // 整个会话没有任何用户消息时，才退化为独立轨迹节点
    loose.forEach(function (st) { nodes.push(st); });
    return nodes;
  }

  var FLOW_UI_KEY = "pmind.flow.ui.v1";

  async function loadFlowUiPrefs() {
    // 先读本地（快），再以服务端为准（iframe 里 localStorage 可能不可用/不持久）
    try {
      var raw = window.localStorage.getItem(FLOW_UI_KEY);
      if (raw) applyFlowUiPrefs(JSON.parse(raw));
    } catch (error) { /* 忽略 */ }
    try {
      var res = await apiGet("flow/ui", {});
      if (res && res.prefs) applyFlowUiPrefs(res.prefs);
    } catch (error) { /* 桥接未就绪时退回本地值 */ }
    updateFlowButtonLabels();
  }

  function applyFlowUiPrefs(prefs) {
    if (!prefs || typeof prefs !== "object") return;
    if (prefs.flowOrder === "desc" || prefs.flowOrder === "asc") view.ui.flowOrder = prefs.flowOrder;
    if ("collapsedUser" in prefs) view.ui.collapsedUser = !!prefs.collapsedUser;
    if ("collapsedAssistant" in prefs) view.ui.collapsedAssistant = !!prefs.collapsedAssistant;
    if ("collapsedTools" in prefs) view.ui.collapsedTools = !!prefs.collapsedTools;
  }

  function saveFlowUiPrefs() {
    var payload = {
      flowOrder: view.ui.flowOrder,
      collapsedUser: !!view.ui.collapsedUser,
      collapsedAssistant: !!view.ui.collapsedAssistant,
      collapsedTools: !!view.ui.collapsedTools,
    };
    try {
      window.localStorage.setItem(FLOW_UI_KEY, JSON.stringify(payload));
    } catch (error) { /* 忽略 */ }
    try {
      apiPost("flow/ui/save", payload).catch(function () {});
    } catch (error) { /* 忽略 */ }
  }

  function cloneFlowList(value) {
    return JSON.parse(JSON.stringify(value || []));
  }

  function markFlowDirty() {
    view.flow.dirty = true;
    view.flow.signature = flowSignature(view.flow.items);
    var cancelBtn = document.getElementById("btn-flow-cancel");
    if (cancelBtn) cancelBtn.style.display = "";
    var meta = document.getElementById("flow-meta");
    if (meta && meta.textContent.indexOf("有未保存修改") < 0) meta.textContent += "（有未保存修改）";
  }

  function cancelFlowEdit() {
    if (!view.flow.baselineItems) return;
    view.flow.items = cloneFlowList(view.flow.baselineItems);
    view.traces = cloneFlowList(view.flow.baselineTraces);
    view.flow.dirty = false;
    view.flow.clearedTraces = false;
    view.flow.droppedTraces = [];
    view.flow.signature = view.flow.baselineSignature || flowSignature(view.flow.items);
    var cancelBtn = document.getElementById("btn-flow-cancel");
    if (cancelBtn) cancelBtn.style.display = "none";
    renderPlatformFlow();
    toast("已复原");
  }

  function clearFlowAll() {
    view.flow.items = [];
    view.traces = [];
    view.flow.clearedTraces = true;
    view.flow.droppedTraces = [];
    markFlowDirty();
    renderPlatformFlow();
    toast("已清空（点“保存到平台流水”后平台流水也会清空；点“取消”可复原）");
  }

  function updateFlowButtonLabels() {
    var orderBtn = document.getElementById("btn-flow-order");
    if (orderBtn) orderBtn.textContent = view.ui.flowOrder === "desc" ? "切换为正序" : "切换为倒序";
    var u = document.getElementById("btn-flow-collapse-user");
    if (u) u.textContent = view.ui.collapsedUser ? "展开所有用户消息" : "折叠所有用户消息";
    var a = document.getElementById("btn-flow-collapse-assistant");
    if (a) a.textContent = view.ui.collapsedAssistant ? "展开所有助手消息" : "折叠所有助手消息";
    var t = document.getElementById("btn-flow-collapse-tools");
    if (t) t.textContent = view.ui.collapsedTools ? "展开所有工具" : "折叠所有工具";
    var autoThink = document.getElementById("btn-flow-auto-think");
    if (autoThink) {
      var on = !!(view.data && view.data.settings && view.data.settings.auto_strip_think);
      autoThink.textContent = on ? "取消自动剥离think" : "开启自动剥离think";
      autoThink.classList.toggle("active", on);
      autoThink.title = on
        ? "已开启：每轮完整结束后自动从平台数据库剥离本轮 think（面板存档保留，可还原）"
        : "开启后每轮完整结束后自动从平台数据库剥离本轮 think（面板存档保留，可还原）";
    }
  }

  function setAllThinkStrip(strip) {
    var changed = 0;
    var total = 0;
    (view.flow.items || []).forEach(function (m) {
      if (!String(m.think || "").trim()) return;
      total++;
      if (!!m.think_strip !== !!strip) {
        m.think_strip = !!strip;
        m.think_touched = (!!m.think_strip !== !m.think_in_db);
        changed++;
      }
    });
    if (!total) {
      toast("当前没有可处理的 think", true);
      return;
    }
    if (!changed) {
      toast(strip ? "所有 think 都已标记为剥离状态" : "所有 think 都已是还原状态");
      return;
    }
    markFlowDirty();
    renderPlatformFlow();
    toast("已标记" + (strip ? "剥离" : "还原") + " " + changed + " 条 think；点“保存到平台流水”后生效");
  }

  function flowThinkStateLabel(item) {
    var strip = !!item.think_strip;
    var inDb = !!item.think_in_db;
    if (strip) return inDb ? "待剥离（点保存生效）" : "已从平台剥离（仅此处可见）";
    return inDb ? "数据库中有" : "待还原（点保存生效）";
  }

  function flowThinkHtml(index) {
    var item = view.flow.items[index];
    if (!item) return "";
    var think = String(item.think || "");
    if (!think.trim()) return "";
    var strip = !!item.think_strip;
    return (
      '<div class="flow-think" data-index="' + index + '">' +
      '<details class="think-details"><summary><span class="think-title">思考</span>' +
      '<span class="think-state">' + esc(flowThinkStateLabel(item)) + '</span></summary>' +
      '<pre class="think-text">' + esc(think) + '</pre></details>' +
      '<button class="ghost think-btn" data-flow-act="think" data-index="' + index + '">' +
      (strip ? "还原数据库" : "剥离数据库") + '</button>' +
      '</div>'
    );
  }

  async function loadPlatformFlow(force) {
    var host = document.getElementById("platform-flow");
    if (!host) return;
    try {
      var params = view.flow.umo ? { umo: view.flow.umo } : {};
      var data = await apiGet("dialogue/history", params);
      var items = (data.items || []).map(function (m) {
        var think = String(m.think || "");
        return {
          hidx: typeof m.hidx === "number" ? m.hidx : null,
          role: m.role || "user",
          text: String(m.text || ""),
          think: think,
          think_in_db: !!m.think_in_db,
          think_strip: !!(think && !m.think_in_db),
          think_touched: false,
        };
      });
      var traces = (view.data && view.data.traces) || [];
      var traceSig = traces.map(function (t) { return t.trace_id || t.started_at || ""; }).join(",");
      var sig = flowSignature(items) + "\u0003" + traceSig;
      // 正在编辑 / 焦点在流水区 / 内容没变：不重绘（避免冲掉输入和滚动位置）
      if (!force && (view.flow.dirty || host.contains(document.activeElement) || sig === view.flow.signature)) {
        return;
      }
      view.flow.umo = data.umo || view.flow.umo || "";
      view.flow.cid = data.cid || "";
      view.flow.title = data.title || "";
      view.flow.items = items;
      view.traces = traces;
      view.flow.signature = sig;
      view.flow.loaded = true;
      view.flow.dirty = false;
      view.flow.clearedTraces = false;
      view.flow.baseCount = typeof data.history_count === "number" ? data.history_count : items.length;
      view.flow.droppedTraces = [];
      view.flow.baselineItems = cloneFlowList(items);
      view.flow.baselineTraces = cloneFlowList(traces);
      view.flow.baselineSignature = sig;
      renderPlatformFlow();
    } catch (error) {
      host.innerHTML = '<div class="empty">读取平台流水失败：' + esc(error.message) + "</div>";
    }
  }

  function flowFeedHtml(pos, label) {
    return (
      '<details class="flow-feed" data-pos="' + pos + '">' +
      "<summary>" + esc(label) + "</summary>" +
      '<textarea class="flow-feed-text" rows="3" placeholder="在这里输入要插入的消息（支持多行，可带 user:/assistant: 前缀）；也可以把 txt 文件拖到这里，会自动解析并批量插入"></textarea>' +
      '<div class="actions">' +
      '<button class="ghost" data-flow-act="insert" data-pos="' + pos + '">插入</button>' +
      '<span class="meta">支持：纯文本 / user:…assistant:… / conversations.db 的 messages 表行（id|session|role|content|…）</span>' +
      "</div></details>"
    );
  }

  function renderPlatformFlow() {
    var host = document.getElementById("platform-flow");
    if (!host) return;
    var items = view.flow.items || [];
    var nodes = buildFlowNodes();
    var meta = document.getElementById("flow-meta");
    if (meta) {
      meta.textContent =
        "最近决策轨迹 · 平台流水（可编辑）：" +
        (view.flow.title ? "「" + view.flow.title + "」　" : "") +
        (view.flow.cid ? "cid " + view.flow.cid.slice(0, 8) + "　" : "") +
        items.length + " 条消息 · 决策 " + (view.traces || []).length + " 条" +
        (view.flow.dirty ? "（有未保存修改）" : "");
    }
    var desc = view.ui.flowOrder === "desc";
    var seq = nodes.slice();
    if (desc) seq.reverse();
    var html = "";
    if (!desc) html += flowFeedHtml(0, "＋ 投喂区：在第 1 条之前插入");
    seq.forEach(function (node) {
      if (node.kind === "trace") {
        html += '<div class="flow-node trace-node">' + traceHtml(node.trace) + "</div>";
        return;
      }
      var index = node.index;
      var role = node.role;
      var collapsed = role === "user" ? view.ui.collapsedUser : (role === "assistant" ? view.ui.collapsedAssistant : false);
      var opts = FLOW_ROLES.map(function (r) {
        return '<option value="' + r + '"' + (r === role ? " selected" : "") + ">" + esc(flowRoleLabel(r)) + "</option>";
      }).join("");
      var toolsHtml = "";
      if (node.tools && node.tools.length) {
        var shownTools = node.tools.filter(function (tool) { return !tool.placeholder; });
        var toolItems = shownTools.map(function (tool) {
          return (
            '<div class="flow-tool" data-index="' + tool.index + '">' +
            '<div class="flow-tool-head">工具结果 #' + (tool.index + 1) + "</div>" +
            '<pre class="flow-tool-text">' + esc(tool.text) + "</pre></div>"
          );
        }).join("");
        var thinkItems = node.tools
          .filter(function (tool) { return tool.placeholder; })
          .map(function (tool) { return flowThinkHtml(tool.index); })
          .join("");
        if (!toolItems && !thinkItems) toolItems = '<div class="flow-tool"><div class="flow-tool-head">（工具调用，无文本结果）</div></div>';
        toolsHtml =
          '<details class="flow-tools"' + (view.ui.collapsedTools ? "" : " open") + ">" +
          "<summary>工具调用 / 结果（" + shownTools.length + " 条）</summary>" + thinkItems + toolItems + "</details>";
      }
      html +=
        '<div class="flow-node">' +
        '<div class="flow-msg role-' + esc(role) + '" data-index="' + index + '">' +
        '<div class="flow-msg-head">' +
        '<span class="badge">#' + (index + 1) + " " + esc(flowRoleLabel(role)) + "</span>" +
        '<select class="flow-role" data-index="' + index + '">' + opts + "</select>" +
        '<button class="ghost" data-flow-act="delete" data-index="' + index + '">删除</button>' +
        "</div>" +
        '<div class="flow-body"' + (collapsed ? ' style="display:none"' : "") + '>' +
        flowThinkHtml(index) +
        '<textarea class="flow-text" rows="3" data-index="' + index + '">' + esc(node.text) + "</textarea>" +
        "</div>" + toolsHtml + "</div>";
      if (node.traces && node.traces.length) {
        html += '<div class="flow-traces">' + node.traces.map(traceHtml).join("") + "</div>";
      }
      html += "</div>" +
        flowFeedHtml(index + 1, "＋ 投喂区：在第 " + (index + 1) + " 条之后 / 第 " + (index + 2) + " 条之前插入");
    });
    if (desc) html += flowFeedHtml(0, "＋ 投喂区：在第 1 条之前插入");
    if (!items.length && !(view.traces || []).length) {
      html = flowFeedHtml(0, "＋ 投喂区（当前没有消息，直接插入新消息）");
    }
    host.innerHTML = html;
    bindPlatformFlow();
    updateFlowButtonLabels();
    var cancelBtn = document.getElementById("btn-flow-cancel");
    if (cancelBtn) cancelBtn.style.display = view.flow.dirty ? "" : "none";
  }

  function flowInsertAt(pos, messages) {
    if (!messages || !messages.length) return 0;
    pos = Math.max(0, Math.min(pos, view.flow.items.length));
    var next = view.flow.items.slice(0, pos).concat(messages, view.flow.items.slice(pos));
    view.flow.items = next;
    markFlowDirty();
    renderPlatformFlow();
    return messages.length;
  }

  function bindPlatformFlow() {
    var host = document.getElementById("platform-flow");
    if (!host) return;

    host.querySelectorAll("textarea.flow-text").forEach(function (box) {
      box.addEventListener("input", function () {
        var idx = Number(box.getAttribute("data-index"));
        if (!view.flow.items[idx]) return;
        view.flow.items[idx].text = box.value;
        markFlowDirty();
      });
    });

    host.querySelectorAll("select.flow-role").forEach(function (sel) {
      sel.addEventListener("change", function () {
        var idx = Number(sel.getAttribute("data-index"));
        if (!view.flow.items[idx]) return;
        var role = normalizeFlowRole(sel.value) || "user";
        view.flow.items[idx].role = role;
        markFlowDirty();
        var row = sel.closest(".flow-msg");
        if (row) {
          row.className = "flow-msg role-" + role;
          var badge = row.querySelector(".badge");
          if (badge) badge.textContent = "#" + (idx + 1) + " " + flowRoleLabel(role);
        }
      });
    });

    host.querySelectorAll('[data-flow-act="think"]').forEach(function (btn) {
      btn.addEventListener("click", function (ev) {
        ev.preventDefault();
        ev.stopPropagation();
        var idx = Number(btn.getAttribute("data-index"));
        var item = view.flow.items[idx];
        if (!item || !String(item.think || "").trim()) return;
        item.think_strip = !item.think_strip;
        item.think_touched = (!!item.think_strip !== !item.think_in_db);
        var wrap = btn.closest(".flow-think");
        var state = wrap ? wrap.querySelector(".think-state") : null;
        btn.textContent = item.think_strip ? "还原数据库" : "剥离数据库";
        if (state) state.textContent = flowThinkStateLabel(item);
        markFlowDirty();
      });
    });

    host.querySelectorAll('[data-flow-act="delete"]').forEach(function (btn) {
      btn.addEventListener("click", function () {
        var idx = Number(btn.getAttribute("data-index"));
        var nodes = buildFlowNodes();
        var node = nodes.find(function (n) { return n.kind === "msg" && n.index === idx; });
        var drop = [idx];
        if (node && node.tools && node.tools.length) {
          node.tools.forEach(function (tool) { drop.push(tool.index); });
        }
        var removedTraces = [];
        if (node && node.traces && node.traces.length) {
          removedTraces = node.traces.slice();
        }
        // 顺手清掉所有悬空轨迹（包括 hobby_grace 这种没有消息正文的兜底记录），
        // 它们都不是当前任何消息的轨迹，不能继续堆在轨迹区顶部
        nodes.forEach(function (n) {
          if (n.kind === "trace" && n.trace) {
            if (removedTraces.indexOf(n.trace) < 0) removedTraces.push(n.trace);
          }
        });
        drop.sort(function (a, b) { return b - a; });
        drop.forEach(function (i) { view.flow.items.splice(i, 1); });
        if (removedTraces.length) {
          view.traces = (view.traces || []).filter(function (t) {
            return removedTraces.indexOf(t) < 0;
          });
          if (!view.flow.droppedTraces) view.flow.droppedTraces = [];
          removedTraces.forEach(function (t) {
            var tid = t && t.trace_id;
            if (tid && view.flow.droppedTraces.indexOf(tid) < 0) {
              view.flow.droppedTraces.push(tid);
            }
          });
        }
        markFlowDirty();
        renderPlatformFlow();
      });
    });

    host.querySelectorAll('[data-flow-act="insert"]').forEach(function (btn) {
      btn.addEventListener("click", function () {
        var pos = Number(btn.getAttribute("data-pos")) || 0;
        var details = btn.closest(".flow-feed");
        var box = details ? details.querySelector("textarea.flow-feed-text") : null;
        var messages = parseFlowInput(box ? box.value : "");
        if (!messages.length) {
          toast("投喂区里没有可解析的消息", true);
          return;
        }
        var n = flowInsertAt(pos, messages);
        toast("已在第 " + (pos + 1) + " 条位置插入 " + n + " 条消息（尚未保存到平台）");
      });
    });

    host.querySelectorAll(".flow-feed").forEach(function (details) {
      var box = details.querySelector("textarea.flow-feed-text");
      if (!box) return;
      ["dragover", "dragenter"].forEach(function (evt) {
        details.addEventListener(evt, function (event) {
          event.preventDefault();
          details.classList.add("dragging");
        });
      });
      details.addEventListener("dragleave", function () {
        details.classList.remove("dragging");
      });
      details.addEventListener("drop", function (event) {
        event.preventDefault();
        details.classList.remove("dragging");
        var files = (event.dataTransfer && event.dataTransfer.files) || [];
        if (!files.length) return;
        var file = files[0];
        var reader = new FileReader();
        reader.onload = function () {
          var messages = parseFlowInput(reader.result);
          if (!messages.length) {
            toast("文件里没有可解析的消息", true);
            return;
          }
          var pos = Number(details.getAttribute("data-pos")) || 0;
          var n = flowInsertAt(pos, messages);
          toast("已从 " + file.name + " 解析并插入 " + n + " 条消息（尚未保存到平台）");
        };
        reader.readAsText(file);
      });
    });
  }

  async function savePlatformFlow() {
    if (!view.flow.umo) {
      toast("没有可保存的会话", true);
      return;
    }
    var items = (view.flow.items || []).map(function (m) {
      var one = { role: m.role || "user", text: String(m.text || "") };
      if (typeof m.hidx === "number") one.hidx = m.hidx;
      if (String(m.think || "").trim() && m.think_touched) one.strip_think = !!m.think_strip;
      return one;
    });
    try {
      var payload = {
        umo: view.flow.umo,
        cid: view.flow.cid || "",
        messages: items,
        clear_traces: !!view.flow.clearedTraces,
      };
      if (typeof view.flow.baseCount === "number") payload.base_count = view.flow.baseCount;
      if (view.flow.droppedTraces && view.flow.droppedTraces.length) {
        payload.drop_traces = view.flow.droppedTraces.slice();
      }
      var res = await apiPost("dialogue/history/save", payload);
      view.flow.dirty = false;
      view.flow.clearedTraces = false;
      var dropped = view.flow.droppedTraces || [];
      if (dropped.length && view.data && view.data.traces) {
        view.data.traces = view.data.traces.filter(function (t) {
          return dropped.indexOf(t && t.trace_id) < 0;
        });
      }
      view.flow.droppedTraces = [];
      var cancelBtn = document.getElementById("btn-flow-cancel");
      if (cancelBtn) cancelBtn.style.display = "none";
      toast("平台流水已保存（" + ((res && res.count) !== undefined ? res.count : items.length) + " 条）");
      await loadPlatformFlow(true);
    } catch (error) {
      toast("保存平台流水失败：" + error.message, true);
    }
  }

  function bindPlatformFlowButtons() {
    var save = document.getElementById("btn-flow-save");
    var reload = document.getElementById("btn-flow-reload");
    var orderBtn = document.getElementById("btn-flow-order");
    var collapseUser = document.getElementById("btn-flow-collapse-user");
    var collapseAssistant = document.getElementById("btn-flow-collapse-assistant");
    var collapseTools = document.getElementById("btn-flow-collapse-tools");
    if (save) save.addEventListener("click", savePlatformFlow);
    if (reload) {
      reload.addEventListener("click", function () {
        view.flow.dirty = false;
        loadPlatformFlow(true);
      });
    }
    if (orderBtn) {
      orderBtn.addEventListener("click", function () {
        view.ui.flowOrder = view.ui.flowOrder === "desc" ? "asc" : "desc";
        saveFlowUiPrefs();
        renderPlatformFlow();
      });
    }
    if (collapseUser) {
      collapseUser.addEventListener("click", function () {
        view.ui.collapsedUser = !view.ui.collapsedUser;
        saveFlowUiPrefs();
        renderPlatformFlow();
      });
    }
    if (collapseAssistant) {
      collapseAssistant.addEventListener("click", function () {
        view.ui.collapsedAssistant = !view.ui.collapsedAssistant;
        saveFlowUiPrefs();
        renderPlatformFlow();
      });
    }
    if (collapseTools) {
      collapseTools.addEventListener("click", function () {
        view.ui.collapsedTools = !view.ui.collapsedTools;
        saveFlowUiPrefs();
        renderPlatformFlow();
      });
    }
    var clearBtn = document.getElementById("btn-flow-clear");
    if (clearBtn) clearBtn.addEventListener("click", clearFlowAll);
    var stripAllBtn = document.getElementById("btn-flow-strip-all-think");
    if (stripAllBtn) stripAllBtn.addEventListener("click", function () { setAllThinkStrip(true); });
    var restoreAllBtn = document.getElementById("btn-flow-restore-all-think");
    if (restoreAllBtn) restoreAllBtn.addEventListener("click", function () { setAllThinkStrip(false); });
    var autoThinkBtn = document.getElementById("btn-flow-auto-think");
    if (autoThinkBtn) {
      autoThinkBtn.addEventListener("click", function () {
        var cur = !!(view.data && view.data.settings && view.data.settings.auto_strip_think);
        var next = !cur;
        autoThinkBtn.disabled = true;
        apiPost("config/patch", { patch: { "mind.auto_strip_think": next ? "true" : "false" } })
          .then(function () {
            if (!view.data) view.data = {};
            if (!view.data.settings) view.data.settings = {};
            view.data.settings.auto_strip_think = next;
            updateFlowButtonLabels();
            toast(next ? "已开启自动剥离 think：之后每轮完整结束后自动剥离本轮 think" : "已取消自动剥离 think");
          })
          .catch(function (error) {
            toast("切换自动剥离 think 失败：" + error.message, true);
          })
          .finally(function () { autoThinkBtn.disabled = false; });
      });
    }
    var cancelBtn = document.getElementById("btn-flow-cancel");
    if (cancelBtn) cancelBtn.addEventListener("click", cancelFlowEdit);
    updateFlowButtonLabels();
  }

  function isEditing() {
    // 只有"正在输入"（文本框/时间选择器/多行文本）才阻止重绘；
    // 点按钮后按钮自己会拿到焦点，不能再因此跳过渲染，否则点了没反应。
    var active = document.activeElement;
    if (!active || typeof active.closest !== "function") return false;
    if (!active.closest("#sessions")) return false;
    var tag = (active.tagName || "").toLowerCase();
    if (tag === "textarea") return true;
    if (tag === "input") {
      var type = (active.type || "text").toLowerCase();
      return type !== "button" && type !== "submit" && type !== "checkbox";
    }
    return false;
  }

  async function load() {
    try {
      var data = await apiGet("state");
      view.data = data;
      view.loadedAt = Date.now();
      // 每块单独兜底：某一块渲染出错时，不让后面的块（尤其提示词输入框）一起空掉
      [
        ["顶部状态", function () { renderHeader(data); }],
        ["全局节奏", function () { renderGlobal(data); }],
        ["B站登录", function () { paintBiliAuth(data); fillBiliCookies(data); }],
        ["会话卡", function () {
          // 正在编辑爱好计划时也不重绘会话卡，避免把用户正在输入的 textarea 冲掉
          if (!isEditing() && !view.editingIntent) renderSessions(data);
        }],
        ["投喂区", function () { renderHobbyFiles(data.hobby_files); bindHobbyDrop(); }],
        ["最近记忆", function () { renderMemories(data); }],
        ["提示词", function () { renderHints(data); }],
        ["出站处理", function () { renderOutbound(data); }],
        ["平台流水", function () {
          // 不在 load() 里直接改 view.traces：正在编辑/已清空时会被 20 秒刷新冲回来
          loadPlatformFlow(false);
        }],
      ].forEach(function (item) {
        try {
          item[1]();
        } catch (error) {
          toast(item[0] + "渲染失败：" + error.message, true);
        }
      });
    } catch (error) {
      toast("读取状态失败：" + error.message, true);
      document.getElementById("runtime").textContent = "读取失败：" + error.message;
    }
  }

  async function handleAction(action, card, button) {
    button = button || null;
    var umo = card.getAttribute("data-umo");
    var kind = null;
    if (action.indexOf("set-dialogue") === 0 || action === "cancel-dialogue" || action === "skip-dialogue" || action === "resume-dialogue" || action === "run-dialogue") kind = "dialogue";
    if (action.indexOf("set-hobby") === 0 || action === "cancel-hobby" || action === "skip-hobby" || action === "resume-hobby" || action === "run-hobby") kind = "hobby";

    if (action === "set-dialogue" || action === "set-hobby") {
      var input = card.querySelector('[data-role="wake-input"][data-kind="' + kind + '"]');
      var iso = fromLocalInput(input.value);
      if (!iso) { toast("请选择有效时间", true); return; }
      await apiPost(kind + "/set", { umo: umo, wake_at: iso });
      toast(kind === "hobby" ? "爱好节奏已更新" : "对话节奏已更新");
    } else if (action === "cancel-dialogue" || action === "cancel-hobby") {
      await apiPost("cancel", { umo: umo, kind: kind });
      toast("已终止" + (kind === "hobby" ? "爱好" : "对话") + "节奏（需手动重新启用）");
    } else if (action === "skip-dialogue" || action === "skip-hobby") {
      await apiPost("cancel", { umo: umo, kind: kind, once: true });
      toast("已取消本次，作业保留；你下次说话后会自动重启");
    } else if (action === "resume-dialogue" || action === "resume-hobby") {
      await apiPost("resume", { umo: umo, kind: kind });
      toast("已重新启用" + (kind === "hobby" ? "爱好" : "对话") + "节奏");
    } else if (action === "run-dialogue" || action === "run-hobby") {
      var moved = await apiPost("run-now", { umo: umo, kind: kind });
      var payload = (moved && moved.data) || moved || {};
      toast(payload.text || ("已提前触发" + (kind === "hobby" ? "爱好" : "对话") + "这一轮"));
    } else if (action === "set-temp") {
      var tempId =
        (button && button.getAttribute("data-temp")) ||
        card.getAttribute("data-temp") ||
        null;
      var box = tempId
        ? card.querySelector('[data-role="temp-input"][data-temp="' + tempId + '"]')
        : null;
      var iso3 = fromLocalInput(box ? box.value : "");
      if (!iso3) { toast("请选择有效时间", true); return; }
      await apiPost("temp/set", { umo: umo, temp_id: tempId, wake_at: iso3 });
      toast("临时提醒时间已更新");
    } else if (action === "cancel-temp") {
      var cancelId =
        (button && button.getAttribute("data-temp")) ||
        card.getAttribute("data-temp") ||
        null;
      await apiPost("temp/cancel", { umo: umo, temp_id: cancelId || null });
      toast("已取消临时提醒");
    } else if (action === "add-temp") {
      var when = card.querySelector('[data-role="temp-when"]').value;
      var note = card.querySelector('[data-role="temp-note"]').value;
      var iso2 = fromLocalInput(when);
      if (!iso2) { toast("请选择时间", true); return; }
      await apiPost("temp/add", { umo: umo, wake_at: iso2, note: note || "临时提醒" });
      toast("已加临时提醒");
    } else if (action === "save-hobby-watch") {
      var urlBox = card.querySelector('[data-role="watch-url"]');
      var partBox = card.querySelector('[data-role="watch-part"]');
      var res = await apiPost("hobby/watch", {
        umo: umo,
        url: urlBox ? urlBox.value.trim() : "",
        part: partBox ? partBox.value.trim() : "",
      });
      toast((res && res.note) || "目标视频已保存");
    } else if (action === "edit-hobby-intent") {
      view.editingIntent = umo;
      if (view.data) renderSessions(view.data);
      return;
    } else if (action === "cancel-hobby-intent") {
      view.editingIntent = null;
      if (view.data) renderSessions(view.data);
      return;
    } else if (action === "save-hobby-intent") {
      var box = card.querySelector('[data-role="intent-input"]');
      var value = box ? box.value : "";
      await apiPost("hobby/intent", { umo: umo, intent: value });
      view.editingIntent = null;
      toast("已更新爱好计划");
    } else if (action === "reset-count") {
      await apiPost("count/reset", { umo: umo });
      toast("计数已清零");
    }
    if (action === "reset-hobby-runs") {
      await apiPost("count/reset", { umo: umo, what: "hobby_runs" });
      toast("爱好轮数已归零");
    }
    await load();
  }

  function bindEvents() {
    bindBiliCheck();
    bindBiliSave();
    document.getElementById("sessions").addEventListener("click", function (event) {
      var button = event.target.closest("button[data-action]");
      if (!button) return;
      var card = button.closest(".card");
      if (!card) return;
      handleAction(button.getAttribute("data-action"), card, button).catch(function (error) {
        toast(error.message, true);
      });
    });

    document.getElementById("btn-refresh").addEventListener("click", function () {
      load();
    });

    document.getElementById("btn-save-cfg").addEventListener("click", function () {
      var patch = {
        "wake.min_interval_minutes": document.getElementById("cfg-random-min").value,
        "wake.max_interval_minutes": document.getElementById("cfg-random-max").value,
        "hobby.min_interval_minutes": document.getElementById("cfg-hobby-min").value,
        "hobby.max_interval_minutes": document.getElementById("cfg-hobby-max").value,
        "hobby.memory_count": document.getElementById("cfg-hobby-mem").value,
        "hobby.flow_count": document.getElementById("cfg-hobby-flow").value,
        "limit.max_consecutive_wakes": document.getElementById("cfg-cap").value,
        "flow.flow_max_age_hours": document.getElementById("cfg-flow-age").value,
        "temp.max_jobs": document.getElementById("cfg-temp-max").value,
        "mind.single_request": document.getElementById("cfg-single").value,
        "memory.mode": document.getElementById("cfg-mem-mode").value,
        "basic.marker_strip_stage": document.getElementById("cfg-marker-strip").value,
        "mind.merge_hobby_topic_into_dialogue": document.getElementById("cfg-hobby-merge").value,
        "mind.reply_fallback_record": document.getElementById("cfg-reply-fallback").value,
        "mind.reply_fallback_delay_seconds": document.getElementById("cfg-reply-fallback-delay").value,
      };
      apiPost("config/patch", { patch: patch })
        .then(function () {
          toast("全局设置已保存");
          return load();
        })
        .catch(function (error) {
          toast(error.message, true);
        });
    });
  }

  function rulesToText(rules) {
    if (!rules) return "";
    if (Array.isArray(rules)) {
      return rules
        .map(function (rule) {
          if (rule && typeof rule === "object") {
            return (rule.pattern || rule.regex || "") + "=>" + (rule.replacement || rule.replace || "");
          }
          return "";
        })
        .filter(Boolean)
        .join("\n");
    }
    return String(rules);
  }

  function textToRules(text) {
    return String(text || "")
      .split(/\r?\n/)
      .map(function (line) {
        var index = line.indexOf("=>");
        if (index < 0) return null;
        return {
          pattern: line.slice(0, index).trim(),
          replacement: line.slice(index + 2),
        };
      })
      .filter(function (rule) {
        return rule && rule.pattern;
      });
  }

  function renderHints(data) {
    var s = (data && data.settings) || {};
    var defaults = (data && data.hint_defaults) || {};
    setValue("cfg-wake-prompt", s.wake_prompt || "");
    setValue("cfg-sd-tool-desc", s.sd_tool_description || "");
    setValue("cfg-output-hint", s.output_hint || "");
    setValue("cfg-wake-hint", s.wake_hint || "");
    setValue("cfg-hobby-hint", s.hobby_hint || "");
    view.hintDefaults = defaults;
  }

  function bindHints() {
    var saveOutput = document.getElementById("btn-save-output-hint");
    var saveWake = document.getElementById("btn-save-wake-hint");
    var resetOutput = document.getElementById("btn-reset-output-hint");
    var resetWake = document.getElementById("btn-reset-wake-hint");
    if (!saveOutput || !saveWake) return;

    var saveSdDesc = document.getElementById("btn-save-sd-tool-desc");
    var resetSdDesc = document.getElementById("btn-reset-sd-tool-desc");
    if (saveSdDesc) {
      saveSdDesc.addEventListener("click", function () {
        apiPost("config/patch", {
          patch: {
            "mind.sd_tool_description": document.getElementById("cfg-sd-tool-desc").value,
          },
        })
          .then(function () {
            toast("工具说明已保存（重载插件后生效）");
            return load();
          })
          .catch(function (error) {
            toast(error.message, true);
          });
      });
    }
    if (resetSdDesc) {
      resetSdDesc.addEventListener("click", function () {
        var value = (view.hintDefaults || {}).sd_tool_description || "";
        document.getElementById("cfg-sd-tool-desc").value = value;
        apiPost("config/patch", { patch: { "mind.sd_tool_description": value } })
          .then(function () {
            toast("已恢复默认工具说明");
            return load();
          })
          .catch(function (error) {
            toast(error.message, true);
          });
      });
    }

    var saveWakePrompt = document.getElementById("btn-save-wake-prompt");
    var resetWakePrompt = document.getElementById("btn-reset-wake-prompt");
    if (saveWakePrompt) {
      saveWakePrompt.addEventListener("click", function () {
        apiPost("config/patch", {
          patch: { "mind.wake_prompt": document.getElementById("cfg-wake-prompt").value },
        })
          .then(function () {
            toast("wake_prompt 已保存");
            return load();
          })
          .catch(function (error) {
            toast(error.message, true);
          });
      });
    }
    if (resetWakePrompt) {
      resetWakePrompt.addEventListener("click", function () {
        var value = (view.hintDefaults || {}).wake_prompt || "";
        document.getElementById("cfg-wake-prompt").value = value;
        apiPost("config/patch", { patch: { "mind.wake_prompt": value } })
          .then(function () {
            toast("已恢复默认 wake_prompt");
            return load();
          })
          .catch(function (error) {
            toast(error.message, true);
          });
      });
    }

    saveOutput.addEventListener("click", function () {
      apiPost("config/patch", {
        patch: { "mind.output_hint": document.getElementById("cfg-output-hint").value },
      })
        .then(function () {
          toast("output_hint 已保存");
          return load();
        })
        .catch(function (error) {
          toast(error.message, true);
        });
    });

    saveWake.addEventListener("click", function () {
      apiPost("config/patch", {
        patch: { "mind.wake_hint": document.getElementById("cfg-wake-hint").value },
      })
        .then(function () {
          toast("wake_hint 已保存");
          return load();
        })
        .catch(function (error) {
          toast(error.message, true);
        });
    });

    if (resetOutput) {
      resetOutput.addEventListener("click", function () {
        var value = (view.hintDefaults || {}).output_hint || "";
        document.getElementById("cfg-output-hint").value = value;
        apiPost("config/patch", { patch: { "mind.output_hint": value } })
          .then(function () {
            toast("已恢复默认 output_hint");
            return load();
          })
          .catch(function (error) {
            toast(error.message, true);
          });
      });
    }

    if (resetWake) {
      resetWake.addEventListener("click", function () {
        var value = (view.hintDefaults || {}).wake_hint || "";
        document.getElementById("cfg-wake-hint").value = value;
        apiPost("config/patch", { patch: { "mind.wake_hint": value } })
          .then(function () {
            toast("已恢复默认 wake_hint");
            return load();
          })
          .catch(function (error) {
            toast(error.message, true);
          });
      });
    }

    var saveHobby = document.getElementById("btn-save-hobby-hint");
    var resetHobby = document.getElementById("btn-reset-hobby-hint");
    if (saveHobby) {
      saveHobby.addEventListener("click", function () {
        apiPost("config/patch", {
          patch: { "mind.hobby_hint": document.getElementById("cfg-hobby-hint").value },
        })
          .then(function () {
            toast("hobby_hint 已保存");
            return load();
          })
          .catch(function (error) {
            toast(error.message, true);
          });
      });
    }
    if (resetHobby) {
      resetHobby.addEventListener("click", function () {
        var value = (view.hintDefaults || {}).hobby_hint || "";
        document.getElementById("cfg-hobby-hint").value = value;
        apiPost("config/patch", { patch: { "mind.hobby_hint": value } })
          .then(function () {
            toast("已恢复默认 hobby_hint");
            return load();
          })
          .catch(function (error) {
            toast(error.message, true);
          });
      });
    }
  }

  function renderOutbound(data) {
    var s = (data && data.outbound) || {};
    setValue("cfg-out-replace", String(s.replace_enabled !== false));
    setValue("cfg-out-rules", rulesToText(s.replace_rules));
    setValue("cfg-out-segment", String(!!s.segment_enabled));
    setValue("cfg-out-seg-pattern", s.segment_pattern || "");
    setValue("cfg-out-seg-max", s.segment_max);
    setValue("cfg-out-seg-interval", s.segment_interval);
    setValue("cfg-out-cleanup", String(!!s.cleanup_enabled));
    setValue("cfg-out-cleanup-pattern", s.cleanup_pattern || "");
  }

  function bindOutbound() {
    var save = document.getElementById("btn-save-outbound");
    if (!save) return;
    save.addEventListener("click", function () {
      var patch = {
        "outbound.replace_enabled": document.getElementById("cfg-out-replace").value,
        "outbound.replace_rules": textToRules(document.getElementById("cfg-out-rules").value),
        "outbound.segment_enabled": document.getElementById("cfg-out-segment").value,
        "outbound.segment_pattern": document.getElementById("cfg-out-seg-pattern").value,
        "outbound.segment_max": document.getElementById("cfg-out-seg-max").value,
        "outbound.segment_interval": document.getElementById("cfg-out-seg-interval").value,
        "outbound.cleanup_enabled": document.getElementById("cfg-out-cleanup").value,
        "outbound.cleanup_pattern": document.getElementById("cfg-out-cleanup-pattern").value,
      };
      apiPost("config/patch", { patch: patch })
        .then(function () {
          toast("出站设置已保存");
          return load();
        })
        .catch(function (error) {
          toast(error.message, true);
        });
    });

    var preview = document.getElementById("btn-preview-outbound");
    if (preview) {
      preview.addEventListener("click", function () {
        var text = document.getElementById("cfg-out-preview-text").value;
        if (!text.trim()) {
          toast("先输入一段话", true);
          return;
        }
        apiPost("outbound/preview", { text: text })
          .then(function (data) {
            var host = document.getElementById("outbound-preview");
            var segments = data.segments || [];
            host.innerHTML =
              "共 " + segments.length + " 段：" +
              segments
                .map(function (seg, index) {
                  return '<div class="quote">#' + (index + 1) + " " + esc(seg) + "</div>";
                })
                .join("");
          })
          .catch(function (error) {
            toast(error.message, true);
          });
      });
    }
  }

  async function start() {
    bindEvents();
    bindHints();
    bindOutbound();
    bindPlatformFlowButtons();
    var bridge = await waitForBridge(8000);
    if (!bridge) {
      document.getElementById("runtime").textContent =
        "无法连接 AstrBot 面板桥接。请从「插件详情 → 视图 → 主动心智」打开本页面。";
      toast("插件面板桥接不可用", true);
      return;
    }
    if (typeof bridge.ready === "function") {
      try {
        var context = await bridge.ready();
        if (context && context.isDark && document.documentElement.dataset.theme !== "dark") {
          document.documentElement.dataset.theme = "dark";
        }
      } catch (error) {
        /* 上下文拿不到也继续 */
      }
    }
    await loadFlowUiPrefs();
    await load();
    if (view.timer) window.clearInterval(view.timer);
    view.timer = window.setInterval(tickCountdown, 1000);
    window.setInterval(load, 20000);
  }

  start();
})();
