(() => {
  "use strict";

  const API = {
    meta: "/api/meta",
    persons: "/api/persons",
    summary: "/api/summary",
    receiptSummary: "/api/receipts/summary",
    transactions: "/api/transactions",
    import: "/api/import",
    classify: "/api/classify",
    activeModel: "/api/models/active",
    financialAdvice: "/api/ai/financial-advice",
    exportHtml: "/api/export/html",
    exportCsv: "/api/export/csv",
    receiptExportHtml: "/api/export/receipts/html",
    receiptExportCsv: "/api/export/receipts/csv",
  };

  const state = {
    meta: { filters: {}, imports: [], persons: [], model_profiles: [], active_model_profile: null },
    summary: { months: [], totals: {}, breakdowns: {} },
    receiptSummary: { totals: {}, days: [], months: [], breakdowns: {}, recent: [], largest: [] },
    transactions: { items: [], total: 0, page: 1, page_size: 50, pages: 0 },
    chartTransactions: [],
    selectedMonths: new Set(),
    selectedPersonId: null,
    view: dashboardViewFromUrl(),
    views: {
      receipts: {
        filters: {}, page: 1, pageSize: 50, sortBy: "transaction_time", sortDir: "desc",
        trendMode: "daily", detailMode: "recognized", advancedOpen: false,
      },
      spending: {
        filters: {}, page: 1, pageSize: 50, sortBy: "transaction_time", sortDir: "desc",
        trendMode: "daily", advancedOpen: false,
      },
    },
    dashboardRequest: 0,
    transactionRequest: 0,
  };

  const el = {};
  const moneyFormatter = new Intl.NumberFormat("zh-CN", {
    style: "currency",
    currency: "CNY",
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
  const numberFormatter = new Intl.NumberFormat("zh-CN");

  document.addEventListener("DOMContentLoaded", initialize);

  async function initialize() {
    cacheElements();
    bindEvents();
    applyViewPresentation();
    setGlobalLoading(true, "正在读取本地账本…");
    try {
      await loadMeta(false);
      if (selectedPersonParam()) await loadMeta(false);
      const months = availableMonths();
      if (months.length) {
        state.selectedMonths.add(months[0]);
        currentViewState().trendMode = "daily";
        renderMonthSelector();
        showEmptyState(false);
        await loadDashboard();
      } else {
        renderMonthSelector();
        showEmptyState(true);
      }
    } catch (error) {
      showNotice(error.message || "无法读取账本，请确认本地服务已启动。", "error", 8000);
      showEmptyState(true);
    } finally {
      setGlobalLoading(false);
    }
  }

  function cacheElements() {
    const ids = [
      "data-caption",
      "import-button", "file-input", "notice-region", "month-selector", "person-selector",
      "rename-person",
      "rename-person-dialog", "rename-person-form", "rename-person-input",
      "delete-person", "delete-person-help", "cancel-rename-person", "cancel-rename-person-icon",
      "empty-state", "empty-import-button", "dashboard-content", "kpi-net-consumption",
      "kpi-net-change", "kpi-income", "kpi-income-count", "kpi-expense", "kpi-expense-count",
      "kpi-cashflow", "kpi-refund", "kpi-active-days", "kpi-count", "kpi-daily-average",
      "receipt-kpi-total", "receipt-kpi-count", "receipt-kpi-average", "receipt-kpi-maximum",
      "receipt-kpi-active-days", "receipt-kpi-daily-average", "receipt-trend-caption",
      "receipt-trend-chart", "receipt-payer-chart", "receipt-type-chart", "receipt-hour-chart",
      "receipt-attention-summary", "receipt-recent-list", "receipt-largest-list",
      "trend-caption", "trend-chart", "category-chart", "merchant-chart", "type-chart",
      "payment-chart", "hour-chart", "attention-summary", "refund-list", "large-expense-list",
      "transactions-eyebrow", "transactions-heading", "transactions-table",
      "receipt-detail-mode", "result-count", "export-csv", "export-html", "filter-form", "search-input",
      "toggle-advanced", "advanced-filters", "reset-filters", "table-loading", "table-empty",
      "table-scroll", "transaction-rows", "page-size", "pagination", "global-loading", "loading-label",
      "generate-advice-button", "ai-advice-status", "ai-advice-loading", "ai-advice-error",
      "ai-advice-result", "ai-overview-text", "ai-allocation-list", "ai-risk-list", "ai-action-list",
      "sidebar-title", "receipt-rules-button", "receipt-rules-dialog", "receipt-rules-form",
      "receipt-rules-caption", "receipt-rules-loading", "receipt-rules-empty", "receipt-rules-list",
      "save-receipt-rules", "cancel-receipt-rules", "cancel-receipt-rules-icon",
    ];
    ids.forEach((id) => { el[toCamel(id)] = document.getElementById(id); });
  }

  function toCamel(value) {
    return value.replace(/-([a-z])/g, (_, letter) => letter.toUpperCase());
  }

  function dashboardViewFromUrl() {
    return new URLSearchParams(window.location.search).get("view") === "spending" ? "spending" : "receipts";
  }

  function currentViewState() {
    return state.views[state.view];
  }

  async function switchDashboardView(view) {
    const nextView = view === "spending" ? "spending" : "receipts";
    if (nextView === state.view) return;
    state.view = nextView;
    state.transactions = { items: [], total: 0, page: 1, page_size: currentViewState().pageSize, pages: 0 };
    const url = new URL(window.location.href);
    url.searchParams.set("view", state.view);
    window.history.replaceState({}, "", `${url.pathname}${url.search}${url.hash}`);
    applyViewPresentation();
    if (availableMonths().length) await loadDashboard();
  }

  function applyViewPresentation() {
    const isReceipts = state.view === "receipts";
    document.body.dataset.view = state.view;
    document.title = isReceipts ? "微信收款统计" : "微信消费分析";
    document.querySelectorAll("[data-view-only]").forEach((node) => {
      node.hidden = node.dataset.viewOnly !== state.view;
    });
    document.querySelectorAll("[data-dashboard-view]").forEach((button) => {
      button.setAttribute("aria-pressed", String(button.dataset.dashboardView === state.view));
    });
    document.querySelectorAll("[data-receipts-label]").forEach((node) => {
      node.textContent = isReceipts ? node.dataset.receiptsLabel : node.dataset.spendingLabel;
    });
    if (el.sidebarTitle) el.sidebarTitle.textContent = isReceipts ? "微信收款统计" : "微信消费分析";
    document.querySelectorAll("[data-nav-target]").forEach((link) => {
      link.href = `/?view=${state.view}#${link.dataset.navTarget}`;
    });
    const mobileDashboardLink = document.querySelector(".mobile-nav-item[data-receipts-label]");
    if (mobileDashboardLink) mobileDashboardLink.href = `/?view=${state.view}`;
    restoreFilterForm();
    updateTransactionPresentation();
    updateTrendButtons();
    updateReceiptDetailButtons();
  }

  function restoreFilterForm() {
    if (!el.filterForm) return;
    el.filterForm.reset();
    Object.entries(currentViewState().filters).forEach(([name, value]) => {
      const control = el.filterForm.elements[name];
      if (control) control.value = String(value);
    });
    el.pageSize.value = String(currentViewState().pageSize);
    el.advancedFilters.hidden = !currentViewState().advancedOpen;
    el.toggleAdvanced.setAttribute("aria-expanded", String(currentViewState().advancedOpen));
  }

  function updateTransactionPresentation() {
    const isReceipts = state.view === "receipts";
    const allIncome = isReceipts && state.views.receipts.detailMode === "income";
    el.transactionsEyebrow.textContent = isReceipts ? "收款明细" : "完整明细";
    el.transactionsHeading.textContent = isReceipts
      ? (allIncome ? "全部非退款收入" : "已认定收款")
      : "流水记录";
    el.searchInput.placeholder = isReceipts
      ? "搜索付款方、商品、备注或单号"
      : "搜索商户、商品、备注或单号";
    el.tableEmpty.textContent = isReceipts
      ? (allIncome ? "没有符合当前条件的非退款收入。" : "没有符合当前条件的已认定收款。")
      : "没有符合当前条件的流水。";
    el.transactionsTable.classList.toggle("receipt-transactions-table", isReceipts);
    el.transactionsTable.classList.toggle("spending-transactions-table", !isReceipts);
  }

  function updateReceiptDetailButtons() {
    document.querySelectorAll("[data-receipt-detail-mode]").forEach((button) => {
      button.setAttribute(
        "aria-pressed",
        String(button.dataset.receiptDetailMode === state.views.receipts.detailMode),
      );
    });
  }

  function bindEvents() {
    el.importButton.addEventListener("click", () => el.fileInput.click());
    el.emptyImportButton.addEventListener("click", () => el.fileInput.click());
    el.fileInput.addEventListener("change", importSelectedFiles);
    el.monthSelector.addEventListener("change", onMonthChange);
    el.personSelector.addEventListener("change", onPersonChange);
    el.renamePerson.addEventListener("click", renameSelectedPerson);
    el.renamePersonForm.addEventListener("submit", submitPersonRename);
    el.deletePerson.addEventListener("click", deleteSelectedPerson);
    el.cancelRenamePerson.addEventListener("click", closeRenamePersonDialog);
    el.cancelRenamePersonIcon.addEventListener("click", closeRenamePersonDialog);
    el.generateAdviceButton.addEventListener("click", generateFinancialAdvice);
    el.receiptRulesButton.addEventListener("click", openReceiptRulesDialog);
    el.receiptRulesForm.addEventListener("submit", saveReceiptRules);
    el.cancelReceiptRules.addEventListener("click", closeReceiptRulesDialog);
    el.cancelReceiptRulesIcon.addEventListener("click", closeReceiptRulesDialog);
    bindNavigation();

    document.querySelectorAll("[data-dashboard-view]").forEach((button) => {
      button.addEventListener("click", () => switchDashboardView(button.dataset.dashboardView));
    });

    document.querySelectorAll("[data-trend-mode]").forEach((button) => {
      button.addEventListener("click", () => {
        currentViewState().trendMode = button.dataset.trendMode;
        updateTrendButtons();
        renderTrendChart();
      });
    });

    document.querySelectorAll("[data-receipt-detail-mode]").forEach((button) => {
      button.addEventListener("click", () => {
        const viewState = state.views.receipts;
        viewState.detailMode = button.dataset.receiptDetailMode === "income" ? "income" : "recognized";
        viewState.page = 1;
        updateReceiptDetailButtons();
        updateTransactionPresentation();
        loadTransactions();
      });
    });

    el.toggleAdvanced.addEventListener("click", () => {
      const expanded = el.toggleAdvanced.getAttribute("aria-expanded") === "true";
      el.toggleAdvanced.setAttribute("aria-expanded", String(!expanded));
      el.advancedFilters.hidden = expanded;
      currentViewState().advancedOpen = !expanded;
    });
    el.filterForm.addEventListener("submit", applyFilters);
    el.resetFilters.addEventListener("click", resetFilters);
    el.pageSize.addEventListener("change", () => {
      const viewState = currentViewState();
      viewState.pageSize = Number(el.pageSize.value) || 50;
      viewState.page = 1;
      loadTransactions();
    });

    document.querySelectorAll("th button[data-sort]").forEach((button) => {
      button.addEventListener("click", () => changeSort(button.dataset.sort));
    });
  }

  function bindNavigation() {
    document.querySelectorAll("[data-nav-target]").forEach((link) => {
      link.addEventListener("click", () => setActiveNavigation(link.dataset.navTarget));
    });
    const targets = ["overview", "analytics", "categories", "transactions"]
      .map((id) => document.getElementById(id))
      .filter(Boolean);
    const observer = new IntersectionObserver((entries) => {
      const visible = entries
        .filter((entry) => entry.isIntersecting)
        .sort((a, b) => b.intersectionRatio - a.intersectionRatio)[0];
      if (visible) setActiveNavigation(visible.target.id);
    }, { rootMargin: "-96px 0px -55%", threshold: [0.05, 0.25, 0.6] });
    targets.forEach((target) => observer.observe(target));
  }

  function setActiveNavigation(targetId) {
    document.querySelectorAll("[data-nav-target]").forEach((link) => {
      link.classList.toggle("is-active", link.dataset.navTarget === targetId);
    });
  }

  async function requestJSON(url, options = {}) {
    const response = await fetch(url, {
      ...options,
      headers: options.body instanceof FormData
        ? { ...(options.headers || {}) }
        : { "Content-Type": "application/json", ...(options.headers || {}) },
    });
    const contentType = response.headers.get("content-type") || "";
    let payload;
    if (contentType.includes("application/json")) {
      payload = await response.json();
    } else {
      const text = await response.text();
      payload = { error: text || `请求失败（${response.status}）` };
    }
    if (!response.ok) {
      const message = payload?.error?.message || payload?.error || payload?.message || `请求失败（${response.status}）`;
      throw new Error(String(message));
    }
    return payload?.data ?? payload;
  }

  async function loadMeta(preserveSelection = true) {
    const previous = new Set(state.selectedMonths);
    const previousPersonId = state.selectedPersonId;
    const metaUrl = new URL(API.meta, window.location.origin);
    if (previousPersonId !== null && previousPersonId !== undefined && previousPersonId !== "") {
      metaUrl.searchParams.set("person_id", String(previousPersonId));
    }
    const payload = await requestJSON(metaUrl);
    const filters = payload.filters || {};
    const personSource = Array.isArray(payload.persons) && payload.persons.length ? payload.persons : filters.persons;
    state.meta = {
      filters,
      imports: Array.isArray(payload.imports) ? payload.imports : [],
      persons: normalizePersons(personSource),
      model_profiles: Array.isArray(payload.model_profiles) ? payload.model_profiles : [],
      active_model_profile: payload.active_model_profile ?? null,
    };
    const persons = state.meta.persons;
    if (previousPersonId !== null && previousPersonId !== undefined
      && persons.some((person) => String(person.id) === String(previousPersonId))) {
      state.selectedPersonId = String(previousPersonId);
    } else {
      const fallback = persons.find((person) => numeric(person.transaction_count) > 0)
        || persons.find((person) => String(person.id) === "1")
        || persons[0];
      state.selectedPersonId = fallback ? String(fallback.id) : null;
    }
    const months = availableMonths();
    state.selectedMonths.clear();
    if (preserveSelection) {
      months.forEach((month) => { if (previous.has(month)) state.selectedMonths.add(month); });
    }
    if (!state.selectedMonths.size && months.length) state.selectedMonths.add(months[0]);
    populateFilters();
    restoreFilterForm();
    renderPersonSelector();
    updateDataCaption();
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
          import_count: item.import_count,
          is_system: item.is_system,
          can_delete: item.can_delete,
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

  function availableMonths() {
    return arrayFilter("months").slice().sort((a, b) => String(b).localeCompare(String(a)));
  }

  function arrayFilter(name) {
    const value = state.meta.filters?.[name];
    return Array.isArray(value) ? value.filter((item) => item !== null && item !== "") : [];
  }

  function updateDataCaption() {
    const months = availableMonths();
    const imports = state.meta.imports.length;
    el.dataCaption.textContent = months.length
      ? `${months.length} 个账期 · ${imports} 次导入 · 数据仅保存在此设备`
      : "本地账本 · 数据仅保存在此设备";
  }

  function populateFilters() {
    const mapping = {
      direction: "directions",
      category: "categories",
      transaction_type: "transaction_types",
      payment_method: "payment_methods",
      status: "statuses",
      source_file: "source_files",
    };
    Object.entries(mapping).forEach(([name, key]) => {
      const select = el.filterForm.elements[name];
      populateSelect(select, arrayFilter(key), select?.value || "");
    });
    const filters = state.meta.filters || {};
    ["start_date", "end_date"].forEach((name) => {
      const input = el.filterForm.elements[name];
      if (!input) return;
      input.min = filters.date_min || "";
      input.max = filters.date_max || "";
    });
    const minAmount = el.filterForm.elements.min_amount;
    const maxAmount = el.filterForm.elements.max_amount;
    if (minAmount && filters.amount_min_yuan != null) minAmount.placeholder = String(filters.amount_min_yuan);
    if (maxAmount && filters.amount_max_yuan != null) maxAmount.placeholder = String(filters.amount_max_yuan);
  }

  function populateSelect(select, values, selected) {
    if (!select) return;
    const first = select.options[0]?.cloneNode(true) || new Option("全部", "");
    select.replaceChildren(first);
    values.forEach((value) => select.add(new Option(String(value), String(value))));
    if (selected && values.map(String).includes(String(selected))) select.value = String(selected);
  }

  function renderPersonSelector() {
    if (!el.personSelector) return;
    const persons = state.meta.persons || [];
    el.personSelector.replaceChildren();
    persons.forEach((person) => {
      const option = new Option(String(person.name), String(person.id));
      if (person.transaction_count !== undefined) option.dataset.transactionCount = String(person.transaction_count);
      el.personSelector.add(option);
    });
    el.personSelector.add(new Option("＋ 新建自定义人员", "__new__"));
    el.personSelector.disabled = false;
    if (state.selectedPersonId !== null && state.selectedPersonId !== undefined) {
      el.personSelector.value = String(state.selectedPersonId);
    }
    const selected = persons.find((person) => String(person.id) === String(state.selectedPersonId));
    el.renamePerson.disabled = !selected || selected.is_system === true || selected.name === "未指定";
    updatePersonDeletionControls(selected);
  }

  function renderMonthSelector() {
    const months = availableMonths();
    el.monthSelector.replaceChildren();
    if (months.length > 1) {
      const allOption = new Option(`全部月份（${months.length} 个账期）`, "__all__");
      el.monthSelector.add(allOption);
    }
    months.forEach((month) => {
      el.monthSelector.add(new Option(formatMonth(month), month));
    });
    const allSelected = months.length > 1 && months.every((month) => state.selectedMonths.has(month));
    el.monthSelector.value = allSelected ? "__all__" : [...state.selectedMonths][0] || months[0] || "";
    el.monthSelector.disabled = months.length === 0;
  }

  function formatMonth(month) {
    const [year, value] = String(month).split("-");
    return year && value ? `${year}年${Number(value)}月` : String(month);
  }

  function onMonthChange() {
    const value = el.monthSelector.value;
    const months = availableMonths();
    state.selectedMonths.clear();
    if (value === "__all__") months.forEach((month) => state.selectedMonths.add(month));
    else if (value) state.selectedMonths.add(value);
    currentViewState().page = 1;
    currentViewState().trendMode = state.selectedMonths.size === 1 ? "daily" : "monthly";
    updateTrendButtons();
    resetFinancialAdvice();
    loadDashboard();
  }

  async function onPersonChange() {
    if (el.personSelector.value === "__new__") {
      await createPersonFromSelector();
      return;
    }
    state.selectedPersonId = el.personSelector.value || null;
    currentViewState().filters = {};
    el.filterForm.reset();
    currentViewState().page = 1;
    resetFinancialAdvice();
    setGlobalLoading(true, "正在切换人员…");
    try {
      await loadMeta(false);
      renderMonthSelector();
      const hasMonths = availableMonths().length > 0;
      showEmptyState(!hasMonths);
      currentViewState().trendMode = state.selectedMonths.size === 1 ? "daily" : "monthly";
      updateTrendButtons();
      if (hasMonths) await loadDashboard();
    } catch (error) {
      showNotice(error.message || "人员数据加载失败。", "error");
    } finally {
      setGlobalLoading(false);
    }
  }

  async function createPersonFromSelector() {
    const previousPersonId = state.selectedPersonId;
    const name = window.prompt("请输入自定义人员显示名称");
    const cleanName = String(name || "").trim();
    if (!cleanName) {
      renderPersonSelector();
      return;
    }
    el.personSelector.disabled = true;
    try {
      const person = await requestJSON(API.persons, {
        method: "POST",
        body: JSON.stringify({ name: cleanName }),
      });
      state.selectedPersonId = String(person.id);
      currentViewState().filters = {};
      el.filterForm.reset();
      await loadMeta(false);
      renderMonthSelector();
      currentViewState().page = 1;
      resetFinancialAdvice();
      showNotice(`已新建自定义人员“${person.name}”。`);
      const hasMonths = availableMonths().length > 0;
      showEmptyState(!hasMonths);
      if (hasMonths) await loadDashboard();
    } catch (error) {
      state.selectedPersonId = previousPersonId;
      showNotice(error.message || "新建自定义人员失败。", "error");
    } finally {
      renderPersonSelector();
    }
  }

  function renameSelectedPerson() {
    const current = (state.meta.persons || []).find(
      (person) => String(person.id) === String(state.selectedPersonId),
    );
    if (!current || current.is_system === true || current.name === "未指定") return;
    el.renamePersonInput.value = current.name;
    updatePersonDeletionControls(current);
    el.renamePersonDialog.showModal();
    el.renamePersonInput.focus();
    el.renamePersonInput.select();
  }

  function closeRenamePersonDialog() {
    el.renamePersonDialog.close();
  }

  async function submitPersonRename(event) {
    event.preventDefault();
    const current = (state.meta.persons || []).find(
      (person) => String(person.id) === String(state.selectedPersonId),
    );
    const cleanName = String(el.renamePersonInput.value || "").trim();
    if (!current || !cleanName || cleanName === current.name) {
      closeRenamePersonDialog();
      return;
    }
    el.renamePerson.disabled = true;
    try {
      const person = await requestJSON(`${API.persons}/${encodeURIComponent(current.id)}`, {
        method: "PATCH",
        body: JSON.stringify({ name: cleanName }),
      });
      state.selectedPersonId = String(person.id);
      await loadMeta(true);
      renderMonthSelector();
      closeRenamePersonDialog();
      showNotice(`人员显示名称已修改为“${person.name}”。`);
      await loadDashboard();
    } catch (error) {
      showNotice(error.message || "人员显示名称修改失败。", "error");
    } finally {
      renderPersonSelector();
    }
  }

  function personDeletionMessage(person) {
    if (!person) return "请先选择要管理的人员。";
    if (person.is_system === true || person.name === "未指定") return "系统人员用于承接默认账单，不能删除。";
    const transactionCount = numeric(person.transaction_count);
    const importCount = numeric(person.import_count);
    if (transactionCount || importCount) {
      const details = [];
      if (transactionCount) details.push(`${numberFormatter.format(transactionCount)} 笔流水`);
      if (importCount) details.push(`${numberFormatter.format(importCount)} 条导入记录`);
      return `该人员关联 ${details.join("和")}，不能删除。请先在“导入记录”中修改归属。`;
    }
    if (person.can_delete !== true) return "当前人员不能删除。";
    return "此人员没有关联流水或导入记录；删除只会移除人员配置。";
  }

  function updatePersonDeletionControls(person) {
    if (!el.deletePerson || !el.deletePersonHelp) return;
    const canDelete = person?.can_delete === true;
    const message = personDeletionMessage(person);
    el.deletePerson.disabled = !canDelete;
    el.deletePerson.title = canDelete ? `删除人员“${person.name}”` : message;
    el.deletePersonHelp.textContent = message;
  }

  async function deleteSelectedPerson() {
    const current = (state.meta.persons || []).find(
      (person) => String(person.id) === String(state.selectedPersonId),
    );
    if (!current || current.can_delete !== true) {
      updatePersonDeletionControls(current);
      return;
    }
    const confirmed = window.confirm(
      `确定删除人员“${current.name}”吗？\n\n该人员没有关联账单或导入记录。删除只会移除人员配置，不会影响账单数据。`,
    );
    if (!confirmed) return;

    el.deletePerson.disabled = true;
    setGlobalLoading(true, `正在删除人员“${current.name}”…`);
    let deletionSucceeded = false;
    try {
      await requestJSON(`${API.persons}/${encodeURIComponent(current.id)}`, { method: "DELETE" });
      deletionSucceeded = true;
      closeRenamePersonDialog();
      state.meta.persons = (state.meta.persons || []).filter(
        (person) => String(person.id) !== String(current.id),
      );
      const fallback = state.meta.persons.find((person) => numeric(person.transaction_count) > 0)
        || state.meta.persons.find((person) => String(person.id) === "1")
        || state.meta.persons[0];
      state.selectedPersonId = fallback ? String(fallback.id) : null;
      currentViewState().filters = {};
      currentViewState().page = 1;
      el.filterForm.reset();
      await loadMeta(false);
      renderMonthSelector();
      currentViewState().trendMode = state.selectedMonths.size === 1 ? "daily" : "monthly";
      updateTrendButtons();
      resetFinancialAdvice();
      const hasMonths = availableMonths().length > 0;
      showEmptyState(!hasMonths);
      showNotice(`已删除人员“${current.name}”。`);
      if (hasMonths) await loadDashboard({ throwOnError: true });
    } catch (error) {
      showNotice(
        deletionSucceeded
          ? "人员已删除，但页面刷新失败，请刷新查看。"
          : (error.message || "人员删除失败。"),
        "error",
        8000,
      );
    } finally {
      setGlobalLoading(false);
      renderPersonSelector();
    }
  }

  function receiptRulesUrl() {
    return new URL(`/api/persons/${encodeURIComponent(selectedPersonParam())}/receipt-rules`, window.location.origin);
  }

  async function openReceiptRulesDialog() {
    if (!selectedPersonParam()) {
      showNotice("请先选择账单人员。", "error");
      return;
    }
    el.receiptRulesLoading.hidden = false;
    el.receiptRulesEmpty.hidden = true;
    el.receiptRulesList.hidden = true;
    el.saveReceiptRules.disabled = true;
    const current = (state.meta.persons || []).find(
      (person) => String(person.id) === String(state.selectedPersonId),
    );
    el.receiptRulesCaption.textContent = current ? current.name : "当前人员";
    el.receiptRulesDialog.showModal();
    try {
      const payload = await requestJSON(receiptRulesUrl());
      renderReceiptRules(payload || {});
    } catch (error) {
      el.receiptRulesLoading.textContent = error.message || "收款口径加载失败。";
      showNotice(error.message || "收款口径加载失败。", "error");
    }
  }

  function renderReceiptRules(payload) {
    const source = payload?.rules ?? payload ?? {};
    const items = Array.isArray(source.items) ? source.items : Array.isArray(source) ? source : [];
    const keywords = Array.isArray(source.default_keywords) ? source.default_keywords.filter(Boolean) : [];
    el.receiptRulesCaption.textContent = keywords.length
      ? `自动识别关键词：${keywords.join("、")}`
      : "按交易类型设置是否计入收款";
    el.receiptRulesLoading.hidden = true;
    el.receiptRulesEmpty.hidden = items.length > 0;
    el.receiptRulesList.hidden = items.length === 0;
    el.saveReceiptRules.disabled = items.length === 0;
    el.receiptRulesList.replaceChildren();
    if (!items.length) return;

    const header = document.createElement("div");
    header.className = "receipt-rule-row receipt-rule-header";
    ["交易类型", "非退款收入", "金额", "规则"].forEach((label) => {
      const cell = document.createElement("span");
      cell.textContent = label;
      header.append(cell);
    });
    const fragment = document.createDocumentFragment();
    fragment.append(header);
    items.forEach((item) => {
      const row = document.createElement("div");
      row.className = "receipt-rule-row";
      const name = document.createElement("strong");
      name.textContent = item.transaction_type || "未注明类型";
      name.title = name.textContent;
      const count = document.createElement("span");
      count.textContent = `${numberFormatter.format(numeric(item.transaction_count))} 笔`;
      const value = document.createElement("span");
      value.textContent = currency(amount(item, "amount"));
      const control = document.createElement("div");
      control.className = "receipt-rule-control";
      const select = document.createElement("select");
      select.className = "receipt-rule-select";
      select.dataset.transactionType = String(item.transaction_type || "");
      select.setAttribute("aria-label", `${item.transaction_type || "未注明类型"}的收款规则`);
      select.add(new Option("自动识别", "auto"));
      select.add(new Option("计入收款", "include"));
      select.add(new Option("排除收款", "exclude"));
      select.value = ["auto", "include", "exclude"].includes(item.mode) ? item.mode : "auto";
      const effective = document.createElement("small");
      effective.className = item.included ? "rule-included" : "rule-excluded";
      effective.textContent = item.included ? "当前计入" : "当前排除";
      control.append(select, effective);
      row.append(name, count, value, control);
      fragment.append(row);
    });
    el.receiptRulesList.append(fragment);
  }

  async function saveReceiptRules(event) {
    event.preventDefault();
    const rules = [...el.receiptRulesList.querySelectorAll("select[data-transaction-type]")].map((select) => ({
      transaction_type: select.dataset.transactionType,
      mode: select.value,
    }));
    if (!rules.length) return;
    el.saveReceiptRules.disabled = true;
    try {
      await requestJSON(receiptRulesUrl(), {
        method: "PATCH",
        body: JSON.stringify({ rules }),
      });
      closeReceiptRulesDialog();
      showNotice("收款口径已更新。", "success");
      await loadDashboard();
    } catch (error) {
      showNotice(error.message || "收款口径保存失败。", "error");
    } finally {
      el.saveReceiptRules.disabled = false;
    }
  }

  function closeReceiptRulesDialog() {
    if (el.receiptRulesDialog.open) el.receiptRulesDialog.close();
  }

  function updateTrendButtons() {
    document.querySelectorAll("[data-trend-mode]").forEach((button) => {
      button.setAttribute("aria-pressed", String(button.dataset.trendMode === currentViewState().trendMode));
    });
  }

  function selectedMonthsParam() {
    return [...state.selectedMonths].sort().join(",");
  }

  function selectedPersonParam() {
    return state.selectedPersonId === null || state.selectedPersonId === undefined || state.selectedPersonId === ""
      ? ""
      : String(state.selectedPersonId);
  }

  function selectedPersonNumber() {
    if (!selectedPersonParam()) return null;
    const value = Number(state.selectedPersonId);
    return Number.isFinite(value) ? value : null;
  }

  async function loadDashboard({ throwOnError = false } = {}) {
    const requestId = ++state.dashboardRequest;
    setDashboardBusy(true);
    const requestedView = state.view;
    const summaryUrl = new URL(requestedView === "receipts" ? API.receiptSummary : API.summary, window.location.origin);
    summaryUrl.searchParams.set("months", selectedMonthsParam());
    if (selectedPersonParam()) summaryUrl.searchParams.set("person_id", selectedPersonParam());
    try {
      if (requestedView === "receipts") {
        const [summary] = await Promise.all([
          requestJSON(summaryUrl),
          loadTransactions({ throwOnError }),
        ]);
        if (requestId !== state.dashboardRequest || state.view !== requestedView) return;
        state.receiptSummary = normalizeReceiptSummary(summary);
        renderReceiptSummary();
        renderReceiptCharts();
        renderReceiptAttention();
      } else {
        const [summary, chartTransactions] = await Promise.all([
          requestJSON(summaryUrl),
          loadAllChartTransactions(),
          loadTransactions({ throwOnError }),
        ]);
        if (requestId !== state.dashboardRequest || state.view !== requestedView) return;
        state.summary = normalizeSummary(summary);
        state.chartTransactions = chartTransactions;
        renderSummary();
        renderCharts();
        renderAttention();
      }
      updateExportLinks();
    } catch (error) {
      if (throwOnError) throw error;
      if (requestId === state.dashboardRequest) showNotice(error.message || "分析数据加载失败。", "error");
    } finally {
      if (requestId === state.dashboardRequest) setDashboardBusy(false);
    }
  }

  function normalizeReceiptSummary(payload) {
    const source = payload?.summary ?? payload ?? {};
    const breakdowns = source.breakdowns || {};
    return {
      totals: source.totals || {},
      days: Array.isArray(source.days) ? source.days : [],
      months: Array.isArray(source.months) ? source.months : [],
      breakdowns: {
        counterparty: Array.isArray(breakdowns.counterparty) ? breakdowns.counterparty : [],
        transaction_type: Array.isArray(breakdowns.transaction_type) ? breakdowns.transaction_type : [],
        hour: Array.isArray(breakdowns.hour) ? breakdowns.hour : [],
      },
      recent: Array.isArray(source.recent) ? source.recent : [],
      largest: Array.isArray(source.largest) ? source.largest : [],
    };
  }

  function renderReceiptSummary() {
    const totals = state.receiptSummary.totals || {};
    setText(el.receiptKpiTotal, currency(amount(totals, "receipt")));
    setText(el.receiptKpiCount, numberFormatter.format(numeric(totals.receipt_count)));
    setText(el.receiptKpiAverage, currency(amount(totals, "average_receipt")));
    setText(el.receiptKpiMaximum, currency(amount(totals, "max_receipt")));
    setText(el.receiptKpiActiveDays, numberFormatter.format(numeric(totals.active_days)));
    setText(el.receiptKpiDailyAverage, currency(amount(totals, "daily_average")));
  }

  function receiptBreakdown(name) {
    const rows = state.receiptSummary.breakdowns?.[name];
    return Array.isArray(rows) ? rows : [];
  }

  function renderReceiptCharts() {
    updateTrendButtons();
    renderReceiptTrendChart();
    const payerRows = receiptBreakdown("counterparty").map((row) => ({
      ...row,
      label: receiptCounterparty(row.label),
    }));
    renderBarChart(el.receiptPayerChart, payerRows, { className: "receipt", limit: 8, amountField: "amount" });
    renderDonutChart(el.receiptTypeChart, receiptBreakdown("transaction_type"), {
      centerLabel: "收款合计",
      amountField: "amount",
    });
    renderHourChart(el.receiptHourChart, receiptBreakdown("hour"), "收款");
  }

  function normalizeSummary(payload) {
    const source = payload?.summary ?? payload ?? {};
    return {
      months: Array.isArray(source.months) ? source.months : [],
      totals: source.totals || {},
      breakdowns: source.breakdowns || {},
    };
  }

  async function loadAllChartTransactions() {
    const base = buildTransactionUrl({ page: 1, page_size: 1000, sort_by: "transaction_time", sort_dir: "asc" }, false);
    const first = normalizeTransactionResponse(await requestJSON(base));
    const items = first.items.slice();
    const pages = Math.max(1, Number(first.pages) || Math.ceil((Number(first.total) || 0) / 1000));
    for (let start = 2; start <= pages; start += 4) {
      const batch = [];
      for (let page = start; page < Math.min(start + 4, pages + 1); page += 1) {
        batch.push(requestJSON(buildTransactionUrl({ page, page_size: 1000, sort_by: "transaction_time", sort_dir: "asc" }, false)));
      }
      const results = await Promise.all(batch);
      results.forEach((result) => items.push(...normalizeTransactionResponse(result).items));
    }
    return items;
  }

  function setDashboardBusy(busy) {
    document.getElementById("dashboard-content").setAttribute("aria-busy", String(busy));
    if (!busy) return;
    if (state.view === "receipts" && !state.receiptSummary.days.length && !state.receiptSummary.months.length) {
      [el.receiptTrendChart, el.receiptPayerChart, el.receiptTypeChart, el.receiptHourChart]
        .forEach((container) => renderChartEmpty(container, "正在计算…"));
    } else if (state.view === "spending" && !state.summary.months.length) {
      [el.trendChart, el.categoryChart, el.merchantChart, el.typeChart, el.paymentChart, el.hourChart]
        .forEach((container) => renderChartEmpty(container, "正在计算…"));
    }
  }

  function renderSummary() {
    const totals = state.summary.totals || {};
    const activeDays = numeric(totals.active_days);
    const expense = amount(totals, "expense");
    setText(el.kpiNetConsumption, currency(amount(totals, "net_consumption")));
    setText(el.kpiIncome, currency(amount(totals, "income")));
    setText(el.kpiExpense, currency(expense));
    setText(el.kpiCashflow, signedCurrency(amount(totals, "net_cashflow")));
    setText(el.kpiRefund, currency(amount(totals, "refund")));
    setText(el.kpiCount, numberFormatter.format(numeric(totals.transaction_count)));
    setText(el.kpiIncomeCount, `${numberFormatter.format(numeric(totals.income_count))} 笔`);
    setText(el.kpiExpenseCount, `${numberFormatter.format(numeric(totals.expense_count))} 笔`);
    setText(el.kpiActiveDays, `${numberFormatter.format(activeDays)} 个活跃日`);
    setText(el.kpiDailyAverage, `日均支出 ${currency(activeDays ? expense / activeDays : 0)}`);

    const latest = state.summary.months[state.summary.months.length - 1];
    const change = latest?.net_consumption_change_percent;
    el.kpiNetChange.textContent = change !== null && change !== undefined && Number.isFinite(Number(change))
      ? `较上月 ${Number(change) >= 0 ? "+" : ""}${Number(change).toFixed(1)}%`
      : "支出扣除退款";
  }

  function renderCharts() {
    updateTrendButtons();
    renderTrendChart();
    renderDonutChart(el.categoryChart, breakdown("category"), { centerLabel: "分类支出" });
    renderBarChart(el.merchantChart, breakdown("counterparty"), { className: "merchant", limit: 7, amountField: "expense" });
    renderBarChart(el.typeChart, breakdown("transaction_type"), { className: "type", limit: 7, amountField: "amount" });
    renderDonutChart(el.paymentChart, breakdown("payment_method"), { centerLabel: "支付支出" });
    renderHourChart();
  }

  function breakdown(name) {
    const rows = state.summary.breakdowns?.[name];
    return Array.isArray(rows) ? rows : [];
  }

  function renderTrendChart() {
    if (state.view === "receipts") {
      renderReceiptTrendChart();
      return;
    }
    const trendMode = currentViewState().trendMode;
    const rows = trendMode === "monthly" ? monthlyTrendRows() : dailyTrendRows();
    el.trendCaption.textContent = trendMode === "monthly" ? "按月对比收入与支出" : "按日查看收入与支出";
    if (!rows.length) {
      renderChartEmpty(el.trendChart, "暂无趋势数据");
      return;
    }

    const height = 230;
    const margin = { left: 52, right: 18, top: 30, bottom: 35 };
    const minimumGroupStep = 88;
    const seriesWidth = 38;
    const barWidth = 28;
    const barGap = 8;
    const groupWidth = seriesWidth * 2 + barGap;
    const viewportWidth = Math.max(320, el.trendChart.clientWidth || 820);
    const plotWidth = Math.max(
      viewportWidth - margin.left - margin.right,
      rows.length * minimumGroupStep,
    );
    const width = margin.left + plotWidth + margin.right;
    const plotHeight = height - margin.top - margin.bottom;
    const max = Math.max(1, ...rows.flatMap((row) => [row.income, row.expense]));
    const ceiling = niceCeiling(max);
    const y = (value) => margin.top + plotHeight - (value / ceiling) * plotHeight;
    const groupStep = plotWidth / rows.length;
    const barInset = (seriesWidth - barWidth) / 2;
    const groupX = (index) => margin.left + index * groupStep + (groupStep - groupWidth) / 2;
    const groupCenter = (index) => margin.left + (index + 0.5) * groupStep;
    const svg = svgNode("svg", { width, height, viewBox: `0 0 ${width} ${height}`, preserveAspectRatio: "none" });
    const tooltip = document.createElement("div");
    tooltip.className = "trend-tooltip";
    tooltip.hidden = true;

    for (let tick = 0; tick <= 4; tick += 1) {
      const value = (ceiling * tick) / 4;
      const cy = y(value);
      svg.append(svgNode("line", { x1: margin.left, y1: cy, x2: width - margin.right, y2: cy, class: "chart-axis" }));
      const label = svgNode("text", { x: margin.left - 7, y: cy + 3, "text-anchor": "end", class: "chart-label" });
      label.textContent = compactMoney(value);
      svg.append(label);
    }

    rows.forEach((row, index) => {
      const label = svgNode("text", { x: groupCenter(index), y: height - 10, "text-anchor": "middle", class: "chart-label" });
      label.textContent = row.label;
      svg.append(label);
    });

    rows.forEach((row, index) => {
      const group = svgNode("g", {
        class: "trend-bar-group",
        role: "group",
        "aria-label": `${row.fullLabel || row.label}，收入 ${currency(row.income)}，支出 ${currency(row.expense)}`,
      });
      const hitArea = svgNode("rect", {
        x: margin.left + index * groupStep,
        y: margin.top,
        width: groupStep,
        height: plotHeight,
        class: "trend-hit-area",
      });
      group.append(hitArea);
      const show = (event) => showTrendTooltip(event, tooltip, row, groupCenter(index));
      [
        { key: "income", className: "trend-bar-income", xOffset: barInset },
        { key: "expense", className: "trend-bar-expense", xOffset: seriesWidth + barGap + barInset },
      ].forEach((series) => {
        const value = row[series.key];
        const barHeight = value > 0 ? Math.max(1.5, plotHeight - (y(value) - margin.top)) : 0;
        const bar = svgNode("rect", {
          x: groupX(index) + series.xOffset,
          y: margin.top + plotHeight - barHeight,
          width: barWidth,
          height: barHeight,
          rx: Math.min(3, barWidth / 2),
          class: `trend-bar ${series.className}`,
          tabindex: value > 0 ? "0" : "-1",
          focusable: value > 0 ? "true" : "false",
          role: "button",
          "aria-label": `${row.fullLabel || row.label} ${series.key === "income" ? "收入" : "支出"} ${currency(value)}`,
        });
        const title = svgNode("title");
        title.textContent = `${row.fullLabel || row.label} ${series.key === "income" ? "收入" : "支出"} ${currency(value)}`;
        bar.append(title);
        bar.addEventListener("pointerenter", show);
        bar.addEventListener("pointermove", show);
        bar.addEventListener("focus", show);
        bar.addEventListener("blur", () => { tooltip.hidden = true; });
        group.append(bar);
        if (value > 0) {
          const labelX = groupX(index) + series.xOffset + barWidth / 2;
          const labelY = margin.top + plotHeight - barHeight - 4;
          const valueLabel = svgNode("text", {
            x: labelX,
            y: labelY,
            "aria-hidden": "true",
            "text-anchor": "middle",
            class: `trend-value trend-value-${series.key}`,
          });
          valueLabel.textContent = compactAmountLabel(value);
          group.append(valueLabel);
        }
      });
      group.addEventListener("pointerenter", show);
      group.addEventListener("pointermove", show);
      group.addEventListener("pointerleave", () => { tooltip.hidden = true; });
      svg.append(group);
    });
    el.trendChart.replaceChildren(svg, tooltip);
  }

  function renderReceiptTrendChart() {
    const trendMode = state.views.receipts.trendMode;
    const source = trendMode === "monthly" ? state.receiptSummary.months : state.receiptSummary.days;
    const rows = source
      .slice()
      .sort((a, b) => String(trendMode === "monthly" ? a.month : a.date).localeCompare(
        String(trendMode === "monthly" ? b.month : b.date),
      ))
      .map((row) => {
        const period = String(trendMode === "monthly" ? row.month || "" : row.date || "");
        return {
          label: trendMode === "monthly" ? period.slice(2).replace("-", "/") : period.slice(5).replace("-", "/"),
          fullLabel: trendMode === "monthly" ? formatMonth(period) : period,
          amount: amount(row, "amount"),
          count: numeric(row.transaction_count),
        };
      });
    el.receiptTrendCaption.textContent = trendMode === "monthly" ? "按月查看已认定收款" : "按日查看已认定收款";
    if (!rows.length) {
      renderChartEmpty(el.receiptTrendChart, "暂无已认定收款趋势");
      return;
    }

    const height = 230;
    const margin = { left: 52, right: 18, top: 30, bottom: 35 };
    const minimumStep = 68;
    const barWidth = 30;
    const viewportWidth = Math.max(320, el.receiptTrendChart.clientWidth || 820);
    const plotWidth = Math.max(viewportWidth - margin.left - margin.right, rows.length * minimumStep);
    const width = margin.left + plotWidth + margin.right;
    const plotHeight = height - margin.top - margin.bottom;
    const ceiling = niceCeiling(Math.max(1, ...rows.map((row) => row.amount)));
    const y = (value) => margin.top + plotHeight - (value / ceiling) * plotHeight;
    const step = plotWidth / rows.length;
    const center = (index) => margin.left + (index + 0.5) * step;
    const svg = svgNode("svg", { width, height, viewBox: `0 0 ${width} ${height}`, preserveAspectRatio: "none" });
    const tooltip = document.createElement("div");
    tooltip.className = "trend-tooltip";
    tooltip.hidden = true;

    for (let tick = 0; tick <= 4; tick += 1) {
      const value = (ceiling * tick) / 4;
      const cy = y(value);
      svg.append(svgNode("line", { x1: margin.left, y1: cy, x2: width - margin.right, y2: cy, class: "chart-axis" }));
      const label = svgNode("text", { x: margin.left - 7, y: cy + 3, "text-anchor": "end", class: "chart-label" });
      label.textContent = compactMoney(value);
      svg.append(label);
    }

    rows.forEach((row, index) => {
      const group = svgNode("g", {
        class: "trend-bar-group",
        role: "group",
        "aria-label": `${row.fullLabel}，已认定收款 ${currency(row.amount)}，${numberFormatter.format(row.count)} 笔`,
      });
      const label = svgNode("text", { x: center(index), y: height - 10, "text-anchor": "middle", class: "chart-label" });
      label.textContent = row.label;
      svg.append(label);
      const barHeight = row.amount > 0 ? Math.max(1.5, plotHeight - (y(row.amount) - margin.top)) : 0;
      const bar = svgNode("rect", {
        x: center(index) - barWidth / 2,
        y: margin.top + plotHeight - barHeight,
        width: barWidth,
        height: barHeight,
        rx: 3,
        class: "trend-bar trend-bar-income",
        tabindex: row.amount > 0 ? "0" : "-1",
        focusable: row.amount > 0 ? "true" : "false",
      });
      const show = (event) => showReceiptTrendTooltip(event, tooltip, row, center(index));
      bar.addEventListener("pointerenter", show);
      bar.addEventListener("pointermove", show);
      bar.addEventListener("focus", show);
      bar.addEventListener("blur", () => { tooltip.hidden = true; });
      group.addEventListener("pointerleave", () => { tooltip.hidden = true; });
      group.append(bar);
      if (row.amount > 0) {
        const valueLabel = svgNode("text", {
          x: center(index),
          y: margin.top + plotHeight - barHeight - 4,
          "aria-hidden": "true",
          "text-anchor": "middle",
          class: "trend-value trend-value-income",
        });
        valueLabel.textContent = compactAmountLabel(row.amount);
        group.append(valueLabel);
      }
      svg.append(group);
    });
    el.receiptTrendChart.replaceChildren(svg, tooltip);
  }

  function showReceiptTrendTooltip(event, tooltip, row, svgX) {
    const bounds = el.receiptTrendChart.getBoundingClientRect();
    const scrollLeft = el.receiptTrendChart.scrollLeft;
    const pointerX = Number.isFinite(event.clientX) && event.clientX > 0
      ? event.clientX - bounds.left + scrollLeft
      : svgX;
    const x = Math.max(scrollLeft + 70, Math.min(scrollLeft + bounds.width - 70, pointerX));
    tooltip.replaceChildren();
    const title = document.createElement("strong");
    title.textContent = row.fullLabel;
    const value = trendTooltipRow("income-dot", "已认定收款", row.amount);
    const count = document.createElement("span");
    count.textContent = `${numberFormatter.format(row.count)} 笔`;
    tooltip.append(title, value, count);
    tooltip.style.left = `${x}px`;
    tooltip.hidden = false;
  }

  function showTrendTooltip(event, tooltip, row, svgX) {
    const bounds = el.trendChart.getBoundingClientRect();
    const scrollLeft = el.trendChart.scrollLeft;
    const pointerX = Number.isFinite(event.clientX) && event.clientX > 0
      ? event.clientX - bounds.left + scrollLeft
      : svgX;
    const x = Math.max(scrollLeft + 70, Math.min(scrollLeft + bounds.width - 70, pointerX));
    tooltip.replaceChildren();
    const title = document.createElement("strong");
    title.textContent = row.fullLabel || row.label;
    const income = trendTooltipRow("income-dot", "收入", row.income);
    const expense = trendTooltipRow("expense-dot", "支出", row.expense);
    tooltip.append(title, income, expense);
    tooltip.style.left = `${x}px`;
    tooltip.hidden = false;
  }

  function trendTooltipRow(dotClass, label, value) {
    const row = document.createElement("span");
    const dot = document.createElement("i");
    dot.className = dotClass;
    const text = document.createTextNode(label);
    const amountText = document.createElement("b");
    amountText.textContent = currency(value);
    row.append(dot, text, amountText);
    return row;
  }

  function monthlyTrendRows() {
    return state.summary.months
      .slice()
      .sort((a, b) => String(a.month).localeCompare(String(b.month)))
      .map((row) => ({
        label: String(row.month || "").slice(2).replace("-", "/"),
        fullLabel: formatMonth(row.month),
        income: amount(row, "income"),
        expense: amount(row, "expense"),
      }));
  }

  function dailyTrendRows() {
    const days = new Map();
    state.chartTransactions.forEach((row) => {
      const day = String(row.transaction_time || "").slice(0, 10);
      if (!day) return;
      const current = days.get(day) || { income: 0, expense: 0 };
      const value = amount(row, "amount");
      if (row.direction === "收入") current.income += value;
      else if (row.direction === "支出") current.expense += value;
      days.set(day, current);
    });
    return [...days.entries()].sort(([a], [b]) => a.localeCompare(b)).map(([day, values]) => ({
      label: day.slice(5).replace("-", "/"),
      fullLabel: day,
      ...values,
    }));
  }

  function niceCeiling(value) {
    const power = 10 ** Math.floor(Math.log10(value));
    const normalized = value / power;
    const nice = normalized <= 1 ? 1 : normalized <= 2 ? 2 : normalized <= 5 ? 5 : 10;
    return nice * power;
  }

  function renderBarChart(container, sourceRows, options) {
    const rows = sourceRows
      .map((row) => ({ ...row, chartAmount: amount(row, options.amountField) }))
      .filter((row) => row.chartAmount > 0 || numeric(row.transaction_count) > 0)
      .sort((a, b) => b.chartAmount - a.chartAmount || numeric(b.transaction_count) - numeric(a.transaction_count))
      .slice(0, options.limit);
    if (!rows.length) {
      renderChartEmpty(container, "暂无可用数据");
      return;
    }
    const max = Math.max(...rows.map((row) => row.chartAmount), 1);
    const fragment = document.createDocumentFragment();
    rows.forEach((row) => {
      const wrapper = document.createElement("div");
      wrapper.className = "bar-row";
      const meta = document.createElement("div");
      meta.className = "bar-meta";
      const label = document.createElement("span");
      label.className = "bar-label";
      label.textContent = row.label || "未注明";
      label.title = label.textContent;
      const value = document.createElement("span");
      value.className = "bar-value";
      value.textContent = `${currency(row.chartAmount)} · ${numberFormatter.format(numeric(row.transaction_count))} 笔`;
      const track = document.createElement("div");
      track.className = "bar-track";
      const fill = document.createElement("div");
      fill.className = `bar-fill ${options.className || ""}`;
      fill.style.width = `${Math.max(1, (row.chartAmount / max) * 100)}%`;
      track.append(fill);
      meta.append(label, value);
      wrapper.append(meta, track);
      fragment.append(wrapper);
    });
    container.replaceChildren(fragment);
  }

  function renderDonutChart(container, sourceRows, options = {}) {
    const palette = ["#1f6feb", "#b5473a", "#2f855a", "#d69e2e", "#7c5cbf", "#319795"];
    const ranked = sourceRows
      .map((row) => ({ ...row, chartAmount: amount(row, options.amountField || "expense") }))
      .filter((row) => row.chartAmount > 0)
      .sort((a, b) => b.chartAmount - a.chartAmount);
    if (!ranked.length) {
      renderChartEmpty(container, "暂无可用数据");
      return;
    }

    const visible = ranked.slice(0, 5);
    if (ranked.length > 5) {
      visible.push({
        label: "其他",
        chartAmount: ranked.slice(5).reduce((sum, row) => sum + row.chartAmount, 0),
        transaction_count: ranked.slice(5).reduce((sum, row) => sum + numeric(row.transaction_count), 0),
      });
    }
    const total = visible.reduce((sum, row) => sum + row.chartAmount, 0);

    const visual = document.createElement("div");
    visual.className = "donut-visual";
    const svg = svgNode("svg", {
      class: "donut-svg",
      viewBox: "0 0 220 220",
    });
    const sectors = [];
    let cursor = 0;
    visible.forEach((row, index) => {
      const start = cursor;
      cursor += (row.chartAmount / total) * 360;
      const end = index === visible.length - 1 ? 360 : cursor;
      const sector = svgNode("path", {
        class: "donut-sector",
        d: donutSectorPath(110, 110, 100, 58, start, end),
        fill: palette[index],
        tabindex: "0",
        focusable: "true",
        role: "button",
        "aria-label": `${row.label || "未注明"}，${currency(row.chartAmount)}，${((row.chartAmount / total) * 100).toFixed(1)}%`,
      });
      const title = svgNode("title");
      title.textContent = `${row.label || "未注明"} ${currency(row.chartAmount)} · ${((row.chartAmount / total) * 100).toFixed(1)}%`;
      sector.append(title);
      svg.append(sector);
      sectors.push(sector);
    });
    visual.append(svg);

    const center = document.createElement("div");
    center.className = "donut-center";
    const centerLabel = document.createElement("span");
    centerLabel.textContent = options.centerLabel || "支出合计";
    const centerValue = document.createElement("strong");
    centerValue.textContent = currency(total);
    center.append(centerLabel, centerValue);
    visual.append(center);

    const legend = document.createElement("div");
    legend.className = "donut-legend";
    const tooltip = document.createElement("div");
    tooltip.className = "donut-tooltip";
    tooltip.hidden = true;
    visual.append(tooltip);

    const resetActive = () => {
      sectors.forEach((sector) => sector.classList.remove("is-active"));
      legend.querySelectorAll(".donut-legend-item").forEach((item) => item.classList.remove("is-active"));
      tooltip.hidden = true;
    };
    const activate = (index) => {
      const row = visible[index];
      if (!row) return;
      sectors.forEach((sector, sectorIndex) => sector.classList.toggle("is-active", sectorIndex === index));
      legend.querySelectorAll(".donut-legend-item").forEach((item, itemIndex) => item.classList.toggle("is-active", itemIndex === index));
      tooltip.replaceChildren();
      const label = document.createElement("strong");
      label.textContent = row.label || "未注明";
      const amountText = document.createElement("span");
      amountText.textContent = `${currency(row.chartAmount)} · ${((row.chartAmount / total) * 100).toFixed(1)}%`;
      tooltip.append(label, amountText);
      tooltip.hidden = false;
    };
    sectors.forEach((sector, index) => {
      sector.addEventListener("pointerenter", () => activate(index));
      sector.addEventListener("mouseenter", () => activate(index));
      sector.addEventListener("click", () => activate(index));
      sector.addEventListener("focus", () => activate(index));
    });
    visual.addEventListener("pointerleave", resetActive);
    visible.forEach((row, index) => {
      const item = document.createElement("div");
      item.className = "donut-legend-item";
      item.tabIndex = 0;
      item.setAttribute("role", "button");
      item.setAttribute("aria-label", `${row.label || "未注明"}，${currency(row.chartAmount)}，${((row.chartAmount / total) * 100).toFixed(1)}%`);
      item.addEventListener("pointerenter", () => activate(index));
      item.addEventListener("mouseenter", () => activate(index));
      item.addEventListener("click", () => activate(index));
      item.addEventListener("focus", () => activate(index));
      const swatch = document.createElement("i");
      swatch.style.background = palette[index];
      const label = document.createElement("span");
      label.textContent = row.label || "未注明";
      label.title = label.textContent;
      const value = document.createElement("strong");
      value.textContent = `${((row.chartAmount / total) * 100).toFixed(1)}%`;
      item.append(swatch, label, value);
      legend.append(item);
    });
    visual.append(center);
    container.replaceChildren(visual, legend);
  }

  function donutSectorPath(cx, cy, outerRadius, innerRadius, startAngle, endAngle) {
    const point = (radius, angle) => {
      const radians = ((angle - 90) * Math.PI) / 180;
      return { x: cx + radius * Math.cos(radians), y: cy + radius * Math.sin(radians) };
    };
    const outerStart = point(outerRadius, startAngle);
    const outerEnd = point(outerRadius, endAngle);
    const innerEnd = point(innerRadius, endAngle);
    const innerStart = point(innerRadius, startAngle);
    const largeArc = endAngle - startAngle > 180 ? 1 : 0;
    return [
      `M ${outerStart.x.toFixed(3)} ${outerStart.y.toFixed(3)}`,
      `A ${outerRadius} ${outerRadius} 0 ${largeArc} 1 ${outerEnd.x.toFixed(3)} ${outerEnd.y.toFixed(3)}`,
      `L ${innerEnd.x.toFixed(3)} ${innerEnd.y.toFixed(3)}`,
      `A ${innerRadius} ${innerRadius} 0 ${largeArc} 0 ${innerStart.x.toFixed(3)} ${innerStart.y.toFixed(3)}`,
      "Z",
    ].join(" ");
  }

  function renderHourChart(container = el.hourChart, sourceRows = breakdown("hour"), metricLabel = "交易") {
    const values = Array.from({ length: 24 }, () => 0);
    sourceRows.forEach((row) => {
      const hour = Number.parseInt(String(row.label || "").slice(0, 2), 10);
      if (Number.isInteger(hour) && hour >= 0 && hour < 24) values[hour] += numeric(row.transaction_count);
    });
    if (!values.some(Boolean)) {
      renderChartEmpty(container, "暂无时段数据");
      return;
    }
    const max = Math.max(...values, 1);
    const wrapper = document.createElement("div");
    const grid = document.createElement("div");
    grid.className = "hour-grid";
    values.forEach((count, hour) => {
      const cell = document.createElement("div");
      cell.className = "hour-cell";
      cell.tabIndex = 0;
      const opacity = count ? 0.16 + (count / max) * 0.72 : 0.04;
      cell.style.setProperty("--heat", opacity.toFixed(2));
      cell.dataset.tooltip = `${String(hour).padStart(2, "0")}:00 · ${metricLabel} ${count} 笔`;
      cell.setAttribute("aria-label", cell.dataset.tooltip);
      grid.append(cell);
    });
    const labels = document.createElement("div");
    labels.className = "hour-labels";
    ["00:00", "06:00", "12:00", "18:00", "23:00"].forEach((text) => {
      const label = document.createElement("span");
      label.textContent = text;
      labels.append(label);
    });
    const legend = document.createElement("div");
    legend.className = "heat-legend";
    const low = document.createElement("span");
    low.textContent = "少";
    legend.append(low);
    [0.12, 0.32, 0.54, 0.78].forEach((opacity) => {
      const swatch = document.createElement("i");
      swatch.style.background = `rgba(23, 107, 91, ${opacity})`;
      legend.append(swatch);
    });
    const high = document.createElement("span");
    high.textContent = "多";
    legend.append(high);
    wrapper.append(grid, labels, legend);
    container.replaceChildren(wrapper);
  }

  async function generateFinancialAdvice() {
    if (!state.selectedMonths.size) return;
    el.generateAdviceButton.disabled = true;
    el.aiAdviceLoading.hidden = false;
    el.aiAdviceError.hidden = true;
    el.aiAdviceResult.hidden = true;
    el.aiAdviceStatus.textContent = "正在生成当前账期的分析";
    try {
      const adviceUrl = new URL(API.financialAdvice, window.location.origin);
      if (selectedPersonParam()) adviceUrl.searchParams.set("person_id", selectedPersonParam());
      const advice = await requestJSON(adviceUrl, {
        method: "POST",
        body: JSON.stringify({ months: [...state.selectedMonths].sort(), person_id: selectedPersonNumber() }),
      });
      renderFinancialAdvice(advice || {});
    } catch (error) {
      el.aiAdviceError.textContent = error.message || "AI 分析暂时不可用，请稍后重试。";
      el.aiAdviceError.hidden = false;
      el.aiAdviceStatus.textContent = "生成失败，账单数据与本地分析不受影响";
    } finally {
      el.generateAdviceButton.disabled = false;
      el.aiAdviceLoading.hidden = true;
    }
  }

  function renderFinancialAdvice(advice) {
    el.aiOverviewText.textContent = String(advice.overview || "模型未返回总体判断。");
    renderAllocation(advice.allocation);
    renderAdvicePoints(el.aiRiskList, advice.risks, "暂未发现需要特别关注的项目");
    renderAdvicePoints(el.aiActionList, advice.actions, "暂无额外行动建议");
    const period = advice.period_label || selectedPeriodLabel();
    const model = advice.model_name ? ` · ${advice.model_name}` : "";
    el.aiAdviceStatus.textContent = `${period}${model}`;
    el.aiAdviceResult.hidden = false;
    el.generateAdviceButton.querySelector("span:last-child").textContent = "重新生成";
  }

  function renderAllocation(items) {
    const rows = Array.isArray(items) ? items : [];
    el.aiAllocationList.replaceChildren();
    if (!rows.length) {
      const empty = document.createElement("p");
      empty.className = "ai-empty-text";
      empty.textContent = "模型未返回资金分配建议";
      el.aiAllocationList.append(empty);
      return;
    }
    const fragment = document.createDocumentFragment();
    rows.forEach((item) => {
      const rawPercent = numeric(item?.percent);
      const percent = Math.max(0, Math.min(100, rawPercent > 0 && rawPercent <= 1 ? rawPercent * 100 : rawPercent));
      const row = document.createElement("div");
      row.className = "allocation-row";
      const heading = document.createElement("div");
      heading.className = "allocation-heading";
      const name = document.createElement("strong");
      name.textContent = String(item?.name || "其他资金");
      const value = document.createElement("span");
      const amountValue = item?.amount_yuan;
      value.textContent = amountValue === null || amountValue === undefined
        ? `${percent.toFixed(0)}%`
        : `${percent.toFixed(0)}% · ${currency(amountValue)}`;
      heading.append(name, value);
      const track = document.createElement("div");
      track.className = "allocation-track";
      const fill = document.createElement("div");
      fill.className = "allocation-fill";
      fill.style.width = `${percent}%`;
      track.append(fill);
      row.append(heading, track);
      if (item?.reason) {
        const reason = document.createElement("p");
        reason.textContent = String(item.reason);
        row.append(reason);
      }
      fragment.append(row);
    });
    el.aiAllocationList.append(fragment);
  }

  function renderAdvicePoints(container, items, emptyText) {
    const rows = Array.isArray(items) ? items.filter(Boolean) : [];
    container.replaceChildren();
    if (!rows.length) {
      const item = document.createElement("li");
      item.textContent = emptyText;
      container.append(item);
      return;
    }
    rows.forEach((value) => {
      const item = document.createElement("li");
      item.textContent = typeof value === "string" ? value : String(value?.text || value?.title || value?.description || "");
      if (item.textContent) container.append(item);
    });
  }

  function selectedPeriodLabel() {
    const months = [...state.selectedMonths].sort();
    if (!months.length) return "未选择账期";
    if (months.length === 1) return formatMonth(months[0]);
    return `${formatMonth(months[0])} 至 ${formatMonth(months[months.length - 1])}`;
  }

  function resetFinancialAdvice() {
    el.aiAdviceResult.hidden = true;
    el.aiAdviceError.hidden = true;
    el.aiAdviceLoading.hidden = true;
    el.aiAdviceStatus.textContent = "尚未生成当前账期的分析";
    el.generateAdviceButton.disabled = false;
    el.generateAdviceButton.querySelector("span:last-child").textContent = "生成 AI 分析";
  }

  function receiptCounterparty(value) {
    const label = String(value ?? "").trim();
    return !label || ["/", "-", "无"].includes(label) ? "未注明" : label;
  }

  function renderReceiptAttention() {
    const totals = state.receiptSummary.totals || {};
    el.receiptAttentionSummary.textContent = `${numberFormatter.format(numeric(totals.receipt_count))} 笔已认定收款 · 最大单笔 ${currency(amount(totals, "max_receipt"))}`;
    renderReceiptList(el.receiptRecentList, state.receiptSummary.recent, "暂无最近收款");
    renderReceiptList(el.receiptLargestList, state.receiptSummary.largest, "暂无大额收款");
  }

  function renderReceiptList(container, rows, emptyText) {
    if (!rows.length) {
      const empty = document.createElement("div");
      empty.className = "attention-empty";
      empty.textContent = emptyText;
      container.replaceChildren(empty);
      return;
    }
    const fragment = document.createDocumentFragment();
    rows.forEach((row) => {
      const item = document.createElement("div");
      item.className = "attention-row";
      const text = document.createElement("div");
      text.className = "attention-name";
      const name = document.createElement("span");
      name.textContent = receiptCounterparty(row.counterparty);
      name.title = name.textContent;
      const time = document.createElement("small");
      time.textContent = `${String(row.transaction_time || "").slice(0, 16)} · ${row.transaction_type || "未注明类型"}`;
      text.append(name, time);
      const value = document.createElement("span");
      value.className = "attention-amount amount-income";
      value.textContent = currency(amount(row, "amount"));
      item.append(text, value);
      fragment.append(item);
    });
    container.replaceChildren(fragment);
  }

  function renderAttention() {
    const refunds = state.chartTransactions
      .filter((row) => Boolean(row.is_refund))
      .sort((a, b) => String(b.transaction_time).localeCompare(String(a.transaction_time)));
    const expenses = state.chartTransactions
      .filter((row) => row.direction === "支出")
      .sort((a, b) => amount(b, "amount") - amount(a, "amount"));
    const maxExpense = expenses.length ? amount(expenses[0], "amount") : 0;
    el.attentionSummary.textContent = `${refunds.length} 笔退款 · 最大单笔支出 ${currency(maxExpense)}`;
    renderAttentionList(el.refundList, refunds.slice(0, 5), "暂无退款记录");
    renderAttentionList(el.largeExpenseList, expenses.slice(0, 5), "暂无支出记录");
  }

  function renderAttentionList(container, rows, emptyText) {
    if (!rows.length) {
      const empty = document.createElement("div");
      empty.className = "attention-empty";
      empty.textContent = emptyText;
      container.replaceChildren(empty);
      return;
    }
    const fragment = document.createDocumentFragment();
    rows.forEach((row) => {
      const item = document.createElement("div");
      item.className = "attention-row";
      const text = document.createElement("div");
      text.className = "attention-name";
      const name = document.createElement("span");
      name.textContent = row.counterparty || row.item || "未注明交易对方";
      name.title = name.textContent;
      const time = document.createElement("small");
      time.textContent = `${String(row.transaction_time || "").slice(0, 16)} · ${row.category || "未分类"}`;
      text.append(name, time);
      const value = document.createElement("span");
      value.className = "attention-amount";
      value.textContent = currency(amount(row, "amount"));
      item.append(text, value);
      fragment.append(item);
    });
    container.replaceChildren(fragment);
  }

  async function loadTransactions({ throwOnError = false } = {}) {
    const requestId = ++state.transactionRequest;
    const requestedView = state.view;
    const viewState = currentViewState();
    el.tableLoading.hidden = false;
    el.tableEmpty.hidden = true;
    el.tableScroll.hidden = true;
    try {
      const payload = await requestJSON(buildTransactionUrl({
        page: viewState.page,
        page_size: viewState.pageSize,
        sort_by: viewState.sortBy,
        sort_dir: viewState.sortDir,
      }));
      if (requestId !== state.transactionRequest || requestedView !== state.view) return;
      state.transactions = normalizeTransactionResponse(payload);
      viewState.page = state.transactions.page || viewState.page;
      renderTransactions();
      updateExportLinks();
    } catch (error) {
      if (throwOnError) throw error;
      if (requestId === state.transactionRequest) {
        showNotice(error.message || "流水明细加载失败。", "error");
        el.tableEmpty.textContent = requestedView === "receipts"
          ? "收款明细加载失败，请稍后重试。"
          : "流水加载失败，请稍后重试。";
        el.tableEmpty.hidden = false;
      }
    } finally {
      if (requestId === state.transactionRequest) el.tableLoading.hidden = true;
    }
  }

  function normalizeTransactionResponse(payload) {
    const source = payload?.transactions ?? payload ?? {};
    const items = Array.isArray(source.items) ? source.items : Array.isArray(source.rows) ? source.rows : [];
    const pageSize = currentViewState().pageSize;
    return {
      items,
      total: numeric(source.total ?? items.length),
      page: Math.max(1, numeric(source.page) || 1),
      page_size: numeric(source.page_size) || pageSize,
      pages: Math.max(0, numeric(source.pages) || Math.ceil(numeric(source.total ?? items.length) / (numeric(source.page_size) || pageSize))),
    };
  }

  function buildTransactionUrl(extra = {}, includeFilters = true) {
    const url = new URL(API.transactions, window.location.origin);
    url.searchParams.set("months", selectedMonthsParam());
    if (selectedPersonParam()) url.searchParams.set("person_id", selectedPersonParam());
    if (includeFilters) {
      Object.entries(currentViewState().filters).forEach(([key, value]) => {
        if (value !== "" && value !== null && value !== undefined) url.searchParams.set(key, String(value));
      });
    }
    if (state.view === "receipts") {
      if (state.views.receipts.detailMode === "recognized") {
        url.searchParams.set("is_receipt", "true");
      } else {
        url.searchParams.set("direction", "收入");
        url.searchParams.set("is_refund", "false");
      }
    }
    Object.entries(extra).forEach(([key, value]) => url.searchParams.set(key, String(value)));
    return url;
  }

  function renderTransactions() {
    const { items, total, pages, page } = state.transactions;
    el.resultCount.textContent = `${numberFormatter.format(total)} 条结果`;
    el.tableEmpty.hidden = items.length > 0;
    el.tableScroll.hidden = items.length === 0;
    el.transactionRows.replaceChildren();
    const categories = arrayFilter("categories");
    const fragment = document.createDocumentFragment();
    items.forEach((row) => fragment.append(
      state.view === "receipts" ? receiptTransactionRow(row) : transactionRow(row, categories),
    ));
    el.transactionRows.append(fragment);
    renderPagination(page, pages);
    renderSortIndicators();
  }

  function transactionRow(row, categories) {
    const tr = document.createElement("tr");
    appendTextCell(tr, String(row.transaction_time || "").slice(0, 19));
    appendTextCell(tr, row.transaction_type);
    appendTextCell(tr, row.counterparty);
    appendTextCell(tr, row.item);
    appendTagCell(tr, row.direction, row.direction === "收入" ? "income" : row.direction === "支出" ? "expense" : "");
    appendAmountCell(tr, amount(row, "amount"), row.direction);
    appendTextCell(tr, row.payment_method);
    appendTextCell(tr, row.status);
    appendCodeCell(tr, row.transaction_id);
    appendCodeCell(tr, row.merchant_id);
    appendTextCell(tr, row.note);
    appendTextCell(tr, row.month);

    const categoryCell = document.createElement("td");
    const select = document.createElement("select");
    select.className = "category-select";
    select.setAttribute("aria-label", `修改 ${row.counterparty || "该流水"} 的分类`);
    const options = categories.includes(row.category) ? categories : [row.category, ...categories].filter(Boolean);
    options.forEach((category) => select.add(new Option(category, category)));
    select.value = row.category || "未分类";
    select.addEventListener("change", () => updateCategory(row, select));
    categoryCell.append(select);
    tr.append(categoryCell);

    appendTextCell(tr, categorySourceLabel(row.category_source));
    appendTagCell(tr, row.is_refund ? "退款" : "否", row.is_refund ? "refund" : "");
    appendAmountCell(tr, amount(row, "net_amount"), amount(row, "net_amount") >= 0 ? "收入" : "支出", true);
    appendTextCell(tr, row.source_file);
    return tr;
  }

  function receiptTransactionRow(row) {
    const tr = document.createElement("tr");
    appendTextCell(tr, String(row.transaction_time || "").slice(0, 19));
    appendTextCell(tr, row.transaction_type);
    appendTextCell(tr, receiptCounterparty(row.counterparty));
    appendTextCell(tr, row.item);
    appendAmountCell(tr, amount(row, "amount"), "收入");
    appendReceiptOverrideCell(tr, row);
    appendTextCell(tr, row.status);
    appendCodeCell(tr, row.transaction_id);
    appendTextCell(tr, row.note);
    appendTextCell(tr, row.month);
    appendTextCell(tr, row.source_file);
    return tr;
  }

  function appendReceiptOverrideCell(rowElement, transaction) {
    const cell = document.createElement("td");
    const select = document.createElement("select");
    select.className = "receipt-override-select";
    select.setAttribute("aria-label", `设置 ${receiptCounterparty(transaction.counterparty)} 的收款认定`);
    const isReceipt = transaction.is_receipt === true
      || transaction.is_receipt === 1
      || String(transaction.is_receipt).toLowerCase() === "true";
    select.add(new Option(`自动识别 · ${isReceipt ? "已计入" : "未计入"}`, "auto"));
    select.add(new Option("手工计入", "include"));
    select.add(new Option("手工排除", "exclude"));
    select.value = ["auto", "include", "exclude"].includes(transaction.receipt_override)
      ? transaction.receipt_override
      : "auto";
    select.dataset.mode = select.value;
    select.addEventListener("change", () => updateReceiptOverride(transaction, select));
    cell.append(select);
    rowElement.append(cell);
  }

  async function updateReceiptOverride(transaction, select) {
    const previous = select.dataset.mode || "auto";
    select.disabled = true;
    try {
      await requestJSON(`/api/transactions/${encodeURIComponent(transaction.id)}/receipt`, {
        method: "PATCH",
        body: JSON.stringify({ receipt_override: select.value }),
      });
      showNotice(`已更新“${receiptCounterparty(transaction.counterparty)}”的收款认定。`);
      await loadDashboard();
    } catch (error) {
      select.value = previous;
      showNotice(error.message || "收款认定修改失败。", "error");
    } finally {
      select.disabled = false;
    }
  }

  function appendTextCell(row, value) {
    const cell = document.createElement("td");
    cell.textContent = value == null || value === "" ? "—" : String(value);
    if (cell.textContent !== "—") cell.title = cell.textContent;
    row.append(cell);
  }

  function appendTagCell(row, value, className) {
    const cell = document.createElement("td");
    const tag = document.createElement("span");
    tag.className = `tag ${className || ""}`;
    tag.textContent = value || "—";
    cell.append(tag);
    row.append(cell);
  }

  function appendAmountCell(row, value, direction, showSign = false) {
    const cell = document.createElement("td");
    cell.className = `number-cell ${direction === "收入" ? "amount-income" : direction === "支出" ? "amount-expense" : ""}`;
    const prefix = showSign && Number(value) > 0 ? "+" : "";
    cell.textContent = `${prefix}${Number(value || 0).toFixed(2)}`;
    row.append(cell);
  }

  function appendCodeCell(row, value) {
    const cell = document.createElement("td");
    const span = document.createElement("span");
    span.className = "copy-value";
    span.textContent = value || "—";
    if (value) span.title = String(value);
    cell.append(span);
    row.append(cell);
  }

  function categorySourceLabel(source) {
    return ({ manual: "手工", rule: "本地规则", api: "外部 API", cache: "API 缓存", unclassified: "未分类" })[source] || source || "—";
  }

  async function updateCategory(row, select) {
    const previous = row.category;
    select.disabled = true;
    try {
      const categoryUrl = new URL(`/api/transactions/${encodeURIComponent(row.id)}/category`, window.location.origin);
      if (selectedPersonParam()) categoryUrl.searchParams.set("person_id", selectedPersonParam());
      await requestJSON(categoryUrl, {
        method: "POST",
        body: JSON.stringify({ category: select.value }),
      });
      showNotice(`已将“${row.counterparty || "该流水"}”归类为 ${select.value}。`);
      await loadMeta(true);
      renderMonthSelector();
      resetFinancialAdvice();
      await loadDashboard();
    } catch (error) {
      select.value = previous;
      showNotice(error.message || "分类修改失败。", "error");
    } finally {
      select.disabled = false;
    }
  }

  function renderPagination(current, pages) {
    el.pagination.replaceChildren();
    if (pages <= 1) return;
    el.pagination.append(pageButton("‹", current - 1, current <= 1, "上一页"));
    pageWindow(current, pages).forEach((value) => {
      if (value === "…") {
        const gap = document.createElement("span");
        gap.textContent = "…";
        gap.setAttribute("aria-hidden", "true");
        el.pagination.append(gap);
      } else {
        const button = pageButton(String(value), value, false, `第 ${value} 页`);
        if (value === current) button.setAttribute("aria-current", "page");
        el.pagination.append(button);
      }
    });
    el.pagination.append(pageButton("›", current + 1, current >= pages, "下一页"));
  }

  function pageWindow(current, pages) {
    if (pages <= 7) return Array.from({ length: pages }, (_, index) => index + 1);
    const values = [1];
    if (current > 4) values.push("…");
    const start = Math.max(2, current - 1);
    const end = Math.min(pages - 1, current + 1);
    for (let value = start; value <= end; value += 1) values.push(value);
    if (current < pages - 3) values.push("…");
    values.push(pages);
    return values;
  }

  function pageButton(text, page, disabled, label) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = text;
    button.disabled = disabled;
    button.setAttribute("aria-label", label);
    button.addEventListener("click", () => {
      currentViewState().page = page;
      loadTransactions();
      document.getElementById("transactions-heading").scrollIntoView({ behavior: "smooth", block: "start" });
    });
    return button;
  }

  function changeSort(sortBy) {
    const viewState = currentViewState();
    if (viewState.sortBy === sortBy) viewState.sortDir = viewState.sortDir === "asc" ? "desc" : "asc";
    else {
      viewState.sortBy = sortBy;
      viewState.sortDir = sortBy === "transaction_time" ? "desc" : "asc";
    }
    viewState.page = 1;
    loadTransactions();
  }

  function renderSortIndicators() {
    const viewState = currentViewState();
    document.querySelectorAll("th button[data-sort]").forEach((button) => {
      const indicator = button.querySelector("span");
      const active = button.dataset.sort === viewState.sortBy;
      indicator.textContent = active ? (viewState.sortDir === "asc" ? "↑" : "↓") : "";
      button.closest("th").setAttribute("aria-sort", active ? (viewState.sortDir === "asc" ? "ascending" : "descending") : "none");
    });
  }

  function applyFilters(event) {
    event.preventDefault();
    const values = new FormData(el.filterForm);
    const viewState = currentViewState();
    viewState.filters = {};
    values.forEach((value, key) => {
      const clean = String(value).trim();
      if (clean !== "") viewState.filters[key] = clean;
    });
    viewState.page = 1;
    loadTransactions();
    updateExportLinks();
  }

  function resetFilters() {
    el.filterForm.reset();
    currentViewState().filters = {};
    currentViewState().page = 1;
    loadTransactions();
    updateExportLinks();
  }

  function updateExportLinks() {
    const apply = (anchor, endpoint) => {
      const url = new URL(endpoint, window.location.origin);
      url.searchParams.set("months", selectedMonthsParam());
      if (selectedPersonParam()) url.searchParams.set("person_id", selectedPersonParam());
      Object.entries(currentViewState().filters).forEach(([key, value]) => url.searchParams.set(key, String(value)));
      url.searchParams.set("sort_by", currentViewState().sortBy);
      url.searchParams.set("sort_dir", currentViewState().sortDir);
      anchor.href = url.toString();
    };
    apply(el.exportCsv, state.view === "receipts" ? API.receiptExportCsv : API.exportCsv);
    apply(el.exportHtml, state.view === "receipts" ? API.receiptExportHtml : API.exportHtml);
  }

  async function importSelectedFiles() {
    const files = [...el.fileInput.files];
    if (!files.length) return;
    const form = new FormData();
    files.forEach((file) => form.append("files", file, file.name));
    setGlobalLoading(true, `正在导入 ${files.length} 个账单文件…`);
    el.fileInput.value = "";
    try {
      const result = await requestJSON(API.import, { method: "POST", body: form });
      const inserted = numeric(result.inserted ?? result.inserted_count);
      const updated = numeric(result.updated ?? result.updated_count);
      const failed = numeric(result.failed_count);
      const importedPersons = successfulImportPersons(result);
      const shouldSwitchPerson = importedPersons.length === 1;
      const ownershipNotice = importedPersons.length
        ? `；已按微信昵称自动归属至 ${importedPersons.map((person) => `“${person.name}”`).join("、")}`
        : "";
      showNotice(
        `导入完成：新增 ${inserted} 笔，更新 ${updated} 笔${failed ? `，${failed} 个文件失败` : ""}${ownershipNotice}。`,
        failed ? "error" : "success",
        7000,
      );
      try {
        if (shouldSwitchPerson) {
          state.selectedPersonId = importedPersons[0].id;
          currentViewState().filters = {};
          currentViewState().page = 1;
          el.filterForm.reset();
        }
        await loadMeta(!shouldSwitchPerson);
        renderMonthSelector();
        currentViewState().trendMode = state.selectedMonths.size === 1 ? "daily" : "monthly";
        updateTrendButtons();
        resetFinancialAdvice();
        const hasMonths = availableMonths().length > 0;
        showEmptyState(!hasMonths);
        if (hasMonths) await loadDashboard({ throwOnError: true });
      } catch (_) {
        showNotice(
          "账单已导入，但页面刷新失败，请刷新查看，勿重复导入。",
          "error",
          8000,
        );
      }
    } catch (error) {
      showNotice(error.message || "账单导入失败。", "error", 8000);
    } finally {
      setGlobalLoading(false);
    }
  }

  function successfulImportPersons(result) {
    const persons = new Map();
    const importedFiles = Array.isArray(result?.files) ? result.files : [];
    importedFiles.forEach((file) => {
      if (file?.status !== "success" || file.person_id === null || file.person_id === undefined) return;
      const id = String(file.person_id);
      persons.set(id, {
        id,
        name: String(file.person_name || file.metadata?.nickname || `人员 ${id}`),
      });
    });
    return [...persons.values()];
  }

  function showEmptyState(empty) {
    el.emptyState.hidden = !empty;
    el.dashboardContent.hidden = empty;
    el.monthSelector.disabled = empty;
  }

  function setGlobalLoading(visible, label = "正在加载…") {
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

  function renderChartEmpty(container, message) {
    const empty = document.createElement("div");
    empty.className = "chart-empty";
    empty.textContent = message;
    container.replaceChildren(empty);
  }

  function amount(record, baseName) {
    const yuan = record?.[`${baseName}_yuan`];
    if (yuan !== null && yuan !== undefined && yuan !== "") return Number(yuan) || 0;
    const cents = record?.[`${baseName}_cents`];
    return cents !== null && cents !== undefined && cents !== "" ? (Number(cents) || 0) / 100 : 0;
  }

  function numeric(value) {
    const number = Number(value);
    return Number.isFinite(number) ? number : 0;
  }

  function currency(value) {
    return moneyFormatter.format(numeric(value));
  }

  function signedCurrency(value) {
    const number = numeric(value);
    return `${number > 0 ? "+" : ""}${currency(number)}`;
  }

  function compactMoney(value) {
    const number = numeric(value);
    if (number >= 10000) return `¥${(number / 10000).toFixed(number >= 100000 ? 0 : 1)}万`;
    if (number >= 1000) return `¥${(number / 1000).toFixed(1)}千`;
    return `¥${Math.round(number)}`;
  }

  function compactAmountLabel(value) {
    const number = numeric(value);
    if (number >= 10000) return `${(number / 10000).toFixed(number >= 100000 ? 0 : 1)}万`;
    if (number >= 1000) return `${(number / 1000).toFixed(number >= 10000 ? 0 : 1)}千`;
    return number.toLocaleString("zh-CN", { maximumFractionDigits: number < 100 ? 2 : 1 });
  }

  function formatDateTime(value) {
    if (!value) return "—";
    const text = String(value).replace("T", " ").replace(/\+00:00$/, " UTC");
    return text.slice(0, 19) + (text.endsWith(" UTC") ? " UTC" : "");
  }

  function setText(node, value) {
    node.textContent = value;
  }

  function svgNode(name, attributes = {}) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", name);
    Object.entries(attributes).forEach(([key, value]) => node.setAttribute(key, value));
    return node;
  }
})();
