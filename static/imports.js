(() => {
  "use strict";

  const API = { imports: "/api/imports", persons: "/api/persons", upload: "/api/import" };
  const state = { persons: [] };
  const el = {};

  document.addEventListener("DOMContentLoaded", initialize);

  async function initialize() {
    cacheElements();
    el.importButton.addEventListener("click", () => el.fileInput.click());
    el.fileInput.addEventListener("change", importSelectedFiles);
    el.refreshImports.addEventListener("click", refreshPersonsAndImports);
    await loadPersons();
    await loadImports();
  }

  function cacheElements() {
    [
      "import-button", "file-input", "refresh-imports", "history-list", "imports-summary",
      "notice-region", "global-loading", "loading-label",
    ].forEach((id) => { el[toCamel(id)] = document.getElementById(id); });
  }

  function toCamel(value) {
    return value.replace(/-([a-z])/g, (_, letter) => letter.toUpperCase());
  }

  async function requestJSON(url, options = {}) {
    const headers = options.body instanceof FormData
      ? { ...(options.headers || {}) }
      : { "Content-Type": "application/json", ...(options.headers || {}) };
    const response = await fetch(url, { ...options, headers });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(String(payload.error || payload.message || `请求失败（${response.status}）`));
    }
    return payload?.data ?? payload;
  }

  async function loadImports(render = true) {
    setLoading(true, "正在读取导入记录…");
    try {
      const payload = await requestJSON(`${API.imports}?limit=500`);
      const rows = Array.isArray(payload.items) ? payload.items : [];
      if (render) renderImports(rows);
      return rows;
    } catch (error) {
      showNotice(error.message || "导入记录读取失败。", "error", 8000);
      return null;
    } finally {
      setLoading(false);
    }
  }

  async function refreshPersonsAndImports() {
    const [, rows] = await Promise.all([loadPersons(), loadImports(false)]);
    if (rows) renderImports(rows);
  }

  async function loadPersons() {
    try {
      const payload = await requestJSON(API.persons);
      const source = Array.isArray(payload) ? payload : payload.persons || payload.items || [];
      state.persons = normalizePersons(source);
    } catch (error) {
      state.persons = [];
      showNotice(error.message || "人员列表读取失败，暂时无法更正归属。", "error", 8000);
    }
  }

  function normalizePersons(source) {
    if (!Array.isArray(source)) return [];
    const seen = new Set();
    return source.map((item) => {
      if (item && typeof item === "object") {
        return {
          id: item.id,
          name: item.name || item.nickname || item.label || `人员 ${item.id}`,
          transaction_count: item.transaction_count,
        };
      }
      return { id: item, name: String(item) };
    }).filter((person) => {
      if (person.id === null || person.id === undefined || person.id === "") return false;
      const key = String(person.id);
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    });
  }

  async function importSelectedFiles() {
    const files = [...el.fileInput.files];
    if (!files.length) return;
    const form = new FormData();
    files.forEach((file) => form.append("files", file, file.name));
    el.fileInput.value = "";
    setLoading(true, `正在导入 ${files.length} 个账单文件…`);
    try {
      const result = await requestJSON(API.upload, { method: "POST", body: form });
      const failed = numeric(result.failed_count);
      const importedNames = successfulImportNames(result);
      const ownershipNotice = importedNames.length
        ? `；已按微信昵称自动归属至 ${importedNames.map((name) => `“${name}”`).join("、")}`
        : "";
      showNotice(
        `导入完成：新增 ${numeric(result.inserted ?? result.inserted_count)} 笔，更新 ${numeric(result.updated ?? result.updated_count)} 笔${failed ? `，${failed} 个文件失败` : ""}${ownershipNotice}。`,
        failed ? "error" : "success",
        7000,
      );
      await refreshPersonsAndImports();
    } catch (error) {
      showNotice(error.message || "账单导入失败。", "error", 8000);
    } finally {
      setLoading(false);
    }
  }

  function successfulImportNames(result) {
    const names = new Set();
    const importedFiles = Array.isArray(result?.files) ? result.files : [];
    importedFiles.forEach((file) => {
      if (file?.status !== "success") return;
      const name = String(file.person_name || file.metadata?.nickname || "").trim();
      if (name) names.add(name);
    });
    return [...names];
  }

  function renderImports(rows) {
    const totals = rows.reduce((result, row) => {
      result.success += row.status === "success" ? 1 : 0;
      result.failed += row.status === "success" ? 0 : 1;
      result.inserted += numeric(row.inserted_count ?? row.inserted);
      result.updated += numeric(row.updated_count ?? row.updated);
      result.skipped += numeric(row.skipped_count ?? row.skipped);
      return result;
    }, { success: 0, failed: 0, inserted: 0, updated: 0, skipped: 0 });
    el.importsSummary.textContent = rows.length
      ? `${rows.length} 次导入 · 新增 ${totals.inserted} · 更新 ${totals.updated} · 跳过 ${totals.skipped}${totals.failed ? ` · 失败 ${totals.failed}` : ""}`
      : "还没有导入记录";

    if (!rows.length) {
      const empty = document.createElement("div");
      empty.className = "imports-empty";
      empty.textContent = "还没有导入记录。点击右上角导入第一份账单。";
      el.historyList.replaceChildren(empty);
      return;
    }

    const fragment = document.createDocumentFragment();
    rows.forEach((row) => {
      const item = document.createElement("article");
      item.className = "import-record";
      const head = document.createElement("div");
      head.className = "import-record-head";
      const title = document.createElement("div");
      title.className = "history-title";
      const status = document.createElement("span");
      const succeeded = row.status === "success";
      status.className = `tag ${succeeded ? "income" : "expense"}`;
      status.textContent = succeeded ? "成功" : "失败";
      const file = document.createElement("strong");
      file.textContent = fileName(row.source_file) || "未知文件";
      file.title = file.textContent;
      title.append(status, file);
      const time = document.createElement("time");
      time.className = "history-time";
      time.textContent = formatDateTime(row.imported_at);
      head.append(title, time);

      const counts = document.createElement("div");
      counts.className = "history-counts";
      const months = parseMonths(row.affected_months);
      const metadata = row.metadata_json && typeof row.metadata_json === "object" ? row.metadata_json : {};
      const nickname = String(metadata.nickname || "").trim() || "未识别";
      const currentPerson = String(row.person_name || "").trim() || "未指定";
      counts.textContent = `微信昵称：${nickname} · 当前归属：${currentPerson} · 总计 ${numeric(row.total_rows ?? row.total)} 笔 · 新增 ${numeric(row.inserted_count ?? row.inserted)} · 更新 ${numeric(row.updated_count ?? row.updated)} · 跳过 ${numeric(row.skipped_count ?? row.skipped)}${months.length ? ` · ${months.join("、")}` : ""}`;
      const actions = document.createElement("div");
      actions.className = "import-record-actions";
      const personField = document.createElement("label");
      personField.className = "import-record-person-field";
      const personLabelText = document.createElement("span");
      personLabelText.textContent = "更正归属";
      const personSelect = document.createElement("select");
      personSelect.setAttribute("aria-label", `更正 ${file.textContent} 的归属人员`);
      state.persons.forEach((person) => {
        personSelect.add(new Option(String(person.name), String(person.id)));
      });
      if (row.person_id !== null && row.person_id !== undefined) {
        personSelect.value = String(row.person_id);
      }
      if (row.can_change_person === false) {
        personSelect.disabled = true;
        personSelect.title = "这次导入的流水已被重复或后续导入接管，不能整份更正归属";
      }
      personSelect.addEventListener("change", () => changeImportPerson(row, personSelect));
      personField.append(personLabelText, personSelect);
      actions.append(personField);
      item.append(head, counts, actions);
      if (row.error_message || row.error) {
        const error = document.createElement("div");
        error.className = "history-error";
        error.textContent = row.error_message || row.error;
        item.append(error);
      }
      fragment.append(item);
    });
    el.historyList.replaceChildren(fragment);
  }

  async function changeImportPerson(row, select) {
    const previousPersonId = row.person_id;
    const nextPersonId = select.value;
    if (!nextPersonId || String(previousPersonId) === String(nextPersonId)) return;
    select.disabled = true;
    try {
      const result = await requestJSON(`${API.imports}/${encodeURIComponent(row.id)}`, {
        method: "PATCH",
        body: JSON.stringify({ person_id: Number(nextPersonId) }),
      });
      showNotice(
        `账单归属已更正为“${result.person_name}”，同步移动 ${numeric(result.moved_transactions)} 笔流水。`,
      );
      await refreshPersonsAndImports();
    } catch (error) {
      select.value = String(previousPersonId ?? "");
      showNotice(error.message || "账单归属更正失败。", "error", 8000);
    } finally {
      select.disabled = false;
    }
  }

  function fileName(value) {
    return String(value || "").split(/[\\/]/).pop();
  }

  function parseMonths(value) {
    if (Array.isArray(value)) return value;
    if (!value) return [];
    try {
      const parsed = JSON.parse(value);
      return Array.isArray(parsed) ? parsed : [];
    } catch (_) {
      return [];
    }
  }

  function formatDateTime(value) {
    if (!value) return "时间未知";
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString("zh-CN", { hour12: false });
  }

  function numeric(value) {
    const number = Number(value);
    return Number.isFinite(number) ? number : 0;
  }

  function setLoading(visible, label = "正在加载…") {
    el.loadingLabel.textContent = label;
    el.globalLoading.hidden = !visible;
  }

  function showNotice(message, type = "success", duration = 4500) {
    const notice = document.createElement("div");
    notice.className = `notice ${type === "error" ? "error" : ""}`;
    notice.setAttribute("role", type === "error" ? "alert" : "status");
    notice.textContent = message;
    el.noticeRegion.append(notice);
    window.setTimeout(() => notice.remove(), duration);
  }
})();
