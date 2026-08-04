(() => {
  "use strict";

  const API = {
    meta: "/api/meta",
    activeModel: "/api/models/active",
    classify: "/api/classify",
  };

  const el = {};
  let profiles = [];
  let activeProfile = null;

  document.addEventListener("DOMContentLoaded", initialize);

  async function initialize() {
    cacheElements();
    el.modelProfile.addEventListener("change", changeActiveModel);
    el.classifyButton.addEventListener("click", classifyTransactions);
    setLoading(true, "正在读取设置…");
    try {
      await loadModels();
    } catch (error) {
      showNotice(error.message || "设置读取失败。", "error", 8000);
    } finally {
      setLoading(false);
    }
  }

  function cacheElements() {
    [
      "model-profile", "model-status", "model-provider", "model-name", "model-endpoint",
      "classify-button", "notice-region", "global-loading", "loading-label",
    ].forEach((id) => { el[toCamel(id)] = document.getElementById(id); });
  }

  function toCamel(value) {
    return value.replace(/-([a-z])/g, (_, letter) => letter.toUpperCase());
  }

  async function requestJSON(url, options = {}) {
    const response = await fetch(url, {
      ...options,
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(String(payload.error || payload.message || `请求失败（${response.status}）`));
    }
    return payload?.data ?? payload;
  }

  async function loadModels() {
    const payload = await requestJSON(API.meta);
    profiles = Array.isArray(payload.model_profiles) ? payload.model_profiles : [];
    activeProfile = payload.active_model_profile || null;
    renderModels();
  }

  function renderModels() {
    el.modelProfile.replaceChildren();
    if (!profiles.length) {
      el.modelProfile.add(new Option("未配置外部模型", ""));
      el.modelProfile.disabled = true;
      el.classifyButton.disabled = true;
      renderStatus(null);
      return;
    }
    profiles.forEach((profile) => {
      const label = `${profile.name || profile.id}${profile.model ? ` · ${profile.model}` : ""}`;
      const option = new Option(label, profile.id);
      option.dataset.configured = String(Boolean(profile.configured));
      el.modelProfile.add(option);
    });
    const activeId = typeof activeProfile === "object" ? activeProfile?.id : activeProfile;
    if (activeId && profiles.some((profile) => profile.id === activeId)) el.modelProfile.value = activeId;
    el.modelProfile.disabled = false;
    el.classifyButton.disabled = false;
    renderStatus(profiles.find((profile) => profile.id === el.modelProfile.value) || null);
  }

  function renderStatus(profile) {
    if (!profile) {
      el.modelStatus.textContent = "未配置";
      el.modelStatus.className = "status-label unconfigured";
      el.modelProvider.textContent = "未配置";
      el.modelName.textContent = "未配置";
      el.modelEndpoint.textContent = "未配置";
      return;
    }
    el.modelStatus.textContent = profile.configured ? "API 已就绪" : "待配置";
    el.modelStatus.className = `status-label ${profile.configured ? "configured" : "unconfigured"}`;
    el.modelProvider.textContent = profile.name || profile.id;
    el.modelName.textContent = profile.model || "未提供模型标识";
    el.modelEndpoint.textContent = profile.base_url || "未提供接口地址";
    el.classifyButton.title = profile.configured
      ? "使用本地规则和所选外部 API 分类未分类流水"
      : "仍会先应用本地规则；外部 API 因未配置而不会生效";
  }

  async function changeActiveModel() {
    const selected = el.modelProfile.value;
    const previous = typeof activeProfile === "object" ? activeProfile?.id : activeProfile;
    el.modelProfile.disabled = true;
    try {
      const result = await requestJSON(API.activeModel, {
        method: "POST",
        body: JSON.stringify({ profile_id: selected }),
      });
      activeProfile = result.active_model_profile ?? result.profile ?? selected;
      renderStatus(profiles.find((profile) => profile.id === selected) || null);
      showNotice("智能分类模型已切换。", "success");
    } catch (error) {
      if (previous) el.modelProfile.value = previous;
      renderStatus(profiles.find((profile) => profile.id === previous) || null);
      showNotice(error.message || "模型切换失败。", "error");
    } finally {
      el.modelProfile.disabled = false;
    }
  }

  async function classifyTransactions() {
    const original = el.classifyButton.innerHTML;
    el.classifyButton.disabled = true;
    el.classifyButton.textContent = "分类中…";
    try {
      const result = await requestJSON(API.classify, {
        method: "POST",
        body: JSON.stringify({ force: false }),
      });
      showNotice(
        `分类完成：处理 ${numeric(result.processed)} 笔，更新 ${numeric(result.changed)} 笔，保留未分类 ${numeric(result.unchanged)} 笔。`,
        numeric(result.errors) ? "error" : "success",
        7000,
      );
    } catch (error) {
      showNotice(error.message || "智能分类失败，原有数据未受影响。", "error", 8000);
    } finally {
      el.classifyButton.innerHTML = original;
      el.classifyButton.disabled = false;
    }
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
