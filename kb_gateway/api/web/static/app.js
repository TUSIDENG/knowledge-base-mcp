/**
 * Web 管理面的通用脚本：diff2html 渲染与 HTMX 错误提示。
 */
(function () {
  'use strict';

  /** 提示浮层的默认展示时长（毫秒），到点自动淡出。 */
  const TOAST_DURATION = 3000;

  /**
   * 显示一条浮层提示，默认 3 秒后自动消失。
   *
   * @param {string} message 提示文本。
   * @param {'success'|'error'|'warning'|'info'} [level] 提示级别，决定配色。
   */
  function showToast(message, level) {
    const container = document.getElementById('toast-container');
    if (!container || !message) {
      return;
    }
    const toast = document.createElement('div');
    toast.className = 'toast toast-' + (level || 'info');
    toast.setAttribute('role', level === 'error' ? 'alert' : 'status');
    toast.textContent = message;
    container.appendChild(toast);
    window.requestAnimationFrame(function () {
      toast.classList.add('toast-visible');
    });
    window.setTimeout(function () {
      toast.classList.remove('toast-visible');
      window.setTimeout(function () {
        toast.remove();
      }, 200);
    }, TOAST_DURATION);
  }

  /**
   * 从 HTMX 错误响应中提取可读信息：优先 JSON 的 error 字段，其次解析 HTML 片段文本。
   *
   * @param {XMLHttpRequest} xhr 失败的请求对象。
   * @returns {string} 可直接展示的错误文本。
   */
  function responseMessage(xhr) {
    if (!xhr) {
      return '请求失败';
    }
    try {
      const payload = JSON.parse(xhr.responseText);
      if (payload && payload.error) {
        return String(payload.error);
      }
    } catch (error) {
      // 非 JSON 响应时回退到 HTML 文本或状态码。
    }
    if (xhr.responseText) {
      const text = new window.DOMParser().parseFromString(xhr.responseText, 'text/html').body.textContent;
      const trimmed = (text || '').trim();
      if (trimmed) {
        return trimmed;
      }
    }
    return xhr.statusText || ('请求失败：' + xhr.status);
  }

  /**
   * 把详情片段中的 unified diff 渲染为 diff2html 视图。
   * 页面首次加载和每次 HTMX 片段替换后都会执行。
   */
  function renderDiff() {
    const source = document.getElementById('diff-source');
    const target = document.getElementById('diff');
    if (!source || !target || !window.Diff2Html) {
      return;
    }
    const text = source.textContent || '';
    if (!text.trim()) {
      target.textContent = '';
      return;
    }
    try {
      target.innerHTML = window.Diff2Html.html(text, {
        drawFileList: false,
        matching: 'lines',
        outputFormat: 'side-by-side',
      });
    } catch (error) {
      target.textContent = text;
    }
  }

  /**
   * 在页面顶部展示 HTMX 请求错误，并弹出失败提示。
   *
   * @param {CustomEvent} event htmx:responseError 事件。
   */
  function showError(event) {
    const message = responseMessage(event.detail && event.detail.xhr);
    const box = document.getElementById('error');
    if (box) {
      box.textContent = message;
    }
    showToast(message, 'error');
  }

  /**
   * 打开知识库配置弹窗，并清空上一次残留的表单。
   */
  function openKbDialog() {
    const dialog = document.getElementById('kb-dialog');
    const body = document.getElementById('kb-dialog-body');
    if (!dialog || !body) {
      return;
    }
    body.innerHTML = '<p class="hint">加载中…</p>';
    if (!dialog.open) {
      dialog.showModal();
    }
  }

  /**
   * 关闭知识库配置弹窗。
   */
  function closeKbDialog() {
    const dialog = document.getElementById('kb-dialog');
    if (dialog && dialog.open) {
      dialog.close();
    }
  }

  document.addEventListener('click', function (event) {
    if (event.target.closest('[data-kb-dialog-open]')) {
      openKbDialog();
      return;
    }
    if (event.target.closest('[data-kb-dialog-close]')) {
      closeKbDialog();
      return;
    }
    const dialog = document.getElementById('kb-dialog');
    if (dialog && event.target === dialog) {
      dialog.close();
    }
  });

  /**
   * 刷新向量模型表格片段。
   */
  function refreshModels() {
    if (window.htmx) {
      window.htmx.ajax('GET', '/partials/models', '#model-table');
    }
  }

  /** 弹窗打开时把错误留在弹窗内，否则使用页面级错误区域。 */
  function modelErrorBox() {
    const dialog = document.getElementById('model-dialog');
    return dialog && dialog.open ? document.getElementById('model-form-error') : document.getElementById('error');
  }

  /**
   * 执行模型管理写操作（POST JSON），成功后刷新表格并弹出提示。
   *
   * @param {string} url 目标 API 路径。
   * @param {object} [body] 请求体对象。
   * @param {string} [successMessage] 成功提示文案。
   * @returns {Promise<object|null>} 成功时返回响应，失败时返回 null。
   */
  async function modelAction(url, body, successMessage) {
    const box = modelErrorBox();
    try {
      const resp = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: body ? JSON.stringify(body) : undefined,
      });
      const text = await resp.text();
      let payload = null;
      try {
        payload = text ? JSON.parse(text) : null;
      } catch (error) {
        payload = null;
      }
      if (!resp.ok) {
        const message = (payload && payload.error) || ('操作失败：' + resp.status);
        if (box) box.textContent = message;
        showToast(message, 'error');
        return null;
      }
      if (box) box.textContent = '';
      refreshModels();
      showToast(successMessage || '操作成功', 'success');
      return payload || {};
    } catch (error) {
      const message = '网络错误：' + error;
      if (box) box.textContent = message;
      showToast(message, 'error');
      return null;
    }
  }

  /**
   * OCR 只产出文本，不需要向量维度，选中后把 dim 固定为 0。
   *
   * @param {string} modality text、vision 或 ocr。
   */
  function applyModality(modality) {
    const form = document.getElementById('model-create-form');
    const dimField = document.getElementById('model-dim-field');
    if (!form || !dimField) return;
    const isOcr = modality === 'ocr';
    const dimInput = form.elements.namedItem('dim');
    dimInput.disabled = isOcr;
    dimInput.required = !isOcr;
    dimField.classList.toggle('muted', isOcr);
    if (isOcr) {
      dimInput.value = '0';
    } else if (dimInput.value === '0') {
      dimInput.value = '';
    }
  }

  /**
   * 按模型类型显示对应字段，本地类型额外加载模型清单。
   *
   * @param {string} type online、local 或 builtin。
   */
  function setModelType(type) {
    const form = document.getElementById('model-create-form');
    if (!form) return;
    const local = type === 'local';
    const online = type === 'online';
    document.getElementById('local-model-picker').hidden = !local;
    document.getElementById('model-modality-field').hidden = !local;
    document.getElementById('model-revision-field').hidden = !local;
    document.getElementById('model-autostart-field').hidden = !local;
    document.querySelectorAll('.online-field').forEach(function (field) {
      field.hidden = !online;
    });
    if (!local) {
      form.elements.namedItem('modality').value = 'text';
    } else {
      loadLocalModels();
    }
    applyModality(form.elements.namedItem('modality').value);
  }

  /**
   * 读取已安装与推荐本地模型，构造可选择、可回填的选项列表。
   */
  async function loadLocalModels() {
    const select = document.getElementById('local-model-select');
    const form = document.getElementById('model-create-form');
    if (!select || !form) return;
    const current = form.elements.namedItem('model').value;
    select.disabled = true;
    try {
      const resp = await fetch('/api/models/inventory');
      const payload = await resp.json();
      if (!resp.ok) throw new Error((payload && payload.error) || String(resp.status));
      select.replaceChildren();
      select.add(new Option('手动输入，或从下方选择模型', ''));
      const groups = [
        { label: '已安装模型', items: payload.installed || [] },
        { label: '推荐模型（选择后需下载）', items: (payload.recommended || []).filter(function (item) { return !item.installed; }) },
      ];
      groups.forEach(function (group) {
        if (!group.items.length) return;
        const optgroup = document.createElement('optgroup');
        optgroup.label = group.label;
        group.items.forEach(function (item) {
          const kind = { text: '文本', vision: '视觉', ocr: 'OCR' }[item.kind] || item.kind;
          const option = new Option('[' + kind + '] ' + item.model, item.model);
          option.dataset.kind = item.kind;
          option.dataset.dim = item.dim || '';
          option.dataset.revision = item.revision || '';
          optgroup.appendChild(option);
        });
        select.appendChild(optgroup);
      });
      select.value = current;
    } catch (error) {
      select.replaceChildren(new Option('模型列表读取失败，可手动输入模型 ID', ''));
      const box = modelErrorBox();
      if (box) box.textContent = '读取本地模型列表失败：' + error;
    } finally {
      select.disabled = false;
    }
  }

  /**
   * 打开新增或编辑模型弹窗，并按需使用本地模型预设回填。
   *
   * @param {string|null} profileId 编辑时的配置标识，新增时为 null。
   * @param {object|null} preset 本地模型清单提供的预设。
   */
  async function openModelDialog(profileId, preset) {
    let box = modelErrorBox();
    const form = document.getElementById('model-create-form');
    const dialog = document.getElementById('model-dialog');
    if (!form || !dialog) return;
    form.reset();
    form.elements.namedItem('profile_id').readOnly = Boolean(profileId);
    document.getElementById('model-dialog-title').textContent = profileId ? '编辑模型配置' : '新增模型配置';
    setModelType('online');
    dialog.showModal();
    box = modelErrorBox();
    if (box) box.textContent = '';
    try {
      let payload = preset || null;
      if (profileId) {
        const resp = await fetch('/api/models/' + encodeURIComponent(profileId));
        payload = await resp.json();
        if (!resp.ok) {
          if (box) box.textContent = (payload && payload.error) || ('读取失败：' + resp.status);
          dialog.close();
          return;
        }
      }
      if (payload) {
        const mapping = preset ? { model: 'model', dim: 'dim', revision: 'revision', kind: 'modality' } : null;
        Object.keys(payload).forEach(function (key) {
          const fieldName = mapping ? mapping[key] : key;
          const field = fieldName && form.elements.namedItem(fieldName);
          if (field && payload[key] !== null && payload[key] !== undefined) {
            field.value = payload[key];
          }
        });
        if (preset) {
          form.elements.namedItem('type').value = 'local';
          const name = String(payload.model || '').split('/').pop().toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
          const prefix = { vision: 'local-vision-', ocr: 'local-ocr-' }[payload.kind] || 'local-';
          form.elements.namedItem('profile_id').value = prefix + name;
        }
      }
      setModelType(form.elements.namedItem('type').value);
      applyModality(form.elements.namedItem('modality').value);
    } catch (error) {
      if (box) box.textContent = '网络错误：' + error;
    }
  }

  document.addEventListener('click', function (event) {
    if (event.target.closest('#model-add')) {
      event.preventDefault();
      openModelDialog(null, null);
      return;
    }
    if (event.target.closest('#model-dialog-close, #model-dialog-cancel')) {
      event.preventDefault();
      document.getElementById('model-dialog').close();
      return;
    }
    const openTrigger = event.target.closest('[data-model-open]');
    if (openTrigger) {
      event.preventDefault();
      modelAction('/api/models/open-folder', {
        model: openTrigger.dataset.model,
        revision: openTrigger.dataset.revision || null,
      }, '已打开模型目录');
      return;
    }
    const configureTrigger = event.target.closest('[data-model-configure]');
    if (configureTrigger) {
      event.preventDefault();
      openModelDialog(null, {
        model: configureTrigger.dataset.model,
        kind: configureTrigger.dataset.kind,
        dim: configureTrigger.dataset.dim,
        revision: configureTrigger.dataset.revision,
      });
      return;
    }
    const postTrigger = event.target.closest('[data-model-post]');
    if (postTrigger) {
      event.preventDefault();
      const url = postTrigger.getAttribute('data-model-post');
      const raw = postTrigger.getAttribute('data-body');
      const body = raw ? JSON.parse(raw) : undefined;
      const message = postTrigger.getAttribute('data-toast-success') || '操作成功';
      modelAction(url, body, message);
      return;
    }
    const editTrigger = event.target.closest('[data-model-edit]');
    if (editTrigger) {
      event.preventDefault();
      openModelDialog(editTrigger.getAttribute('data-model-edit'), null);
      return;
    }
    const deleteTrigger = event.target.closest('[data-model-delete]');
    if (deleteTrigger) {
      event.preventDefault();
      const url = deleteTrigger.getAttribute('data-model-delete');
      if (!window.confirm('确认删除该模型配置？')) return;
      const box = document.getElementById('error');
      fetch(url, { method: 'DELETE' })
        .then(async function (resp) {
          if (!resp.ok) {
            const payload = await resp.json().catch(function () { return null; });
            const message = (payload && payload.error) || ('删除失败：' + resp.status);
            if (box) box.textContent = message;
            showToast(message, 'error');
            return;
          }
          if (box) box.textContent = '';
          refreshModels();
          showToast('模型配置已删除', 'success');
        })
        .catch(function (error) {
          if (box) box.textContent = '网络错误：' + error;
          showToast('网络错误：' + error, 'error');
        });
    }
  });

  document.addEventListener('change', function (event) {
    if (event.target.id === 'model-type') {
      setModelType(event.target.value);
      return;
    }
    if (event.target.id === 'local-model-select') {
      const option = event.target.selectedOptions[0];
      const form = document.getElementById('model-create-form');
      if (!option || !option.value || !form) return;
      const kind = option.dataset.kind || 'text';
      form.elements.namedItem('model').value = option.value;
      form.elements.namedItem('modality').value = kind;
      if (kind === 'ocr') {
        applyModality('ocr');
      } else {
        applyModality(kind);
        if (option.dataset.dim) form.elements.namedItem('dim').value = option.dataset.dim;
      }
      form.elements.namedItem('revision').value = option.dataset.revision || '';
      const profileId = form.elements.namedItem('profile_id');
      if (!profileId.value) {
        const name = option.value.split('/').pop().toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
        profileId.value = ({ vision: 'local-vision-', ocr: 'local-ocr-' }[kind] || 'local-') + name;
      }
      return;
    }
    if (event.target.id === 'model-modality') {
      applyModality(event.target.value);
    }
  });

  document.addEventListener('submit', async function (event) {
    const settingsForm = event.target.closest('#model-settings-form');
    if (settingsForm) {
      event.preventDefault();
      const payload = {};
      new FormData(settingsForm).forEach(function (value, key) {
        payload[key] = String(value).trim();
      });
      await modelAction('/api/models/settings', payload, '下载设置已保存');
      return;
    }
    const form = event.target.closest('#model-create-form');
    if (!form) return;
    event.preventDefault();
    const data = {};
    new FormData(form).forEach(function (value, key) {
      data[key] = value;
    });
    ['dim', 'batch_size'].forEach(function (key) {
      if (data[key] !== undefined && data[key] !== '') data[key] = Number(data[key]);
    });
    if (data.batch_size === undefined) delete data.batch_size;
    if (data.modality === 'ocr') data.dim = 0;
    const autostart = data.autostart === 'on' && data.type === 'local';
    delete data.autostart;
    const submit = form.querySelector('button[type="submit"]');
    submit.disabled = true;
    const saved = await modelAction('/api/models', data, '模型配置已保存');
    submit.disabled = false;
    if (!saved) return;
    document.getElementById('model-dialog').close();
    form.reset();
    if (autostart) {
      await modelAction('/api/models/' + encodeURIComponent(data.profile_id) + '/start', null, '模型加载任务已提交');
    }
  });

  const modelDialog = document.getElementById('model-dialog');
  if (modelDialog) {
    modelDialog.addEventListener('click', function (event) {
      if (event.target === modelDialog) modelDialog.close();
    });
  }

  window.refreshModels = refreshModels;
  window.modelAction = modelAction;
  window.showToast = showToast;

  document.addEventListener('DOMContentLoaded', renderDiff);
  document.addEventListener('htmx:afterSwap', renderDiff);
  document.body.addEventListener('htmx:responseError', showError);
  document.body.addEventListener('closeKbDialog', closeKbDialog);
  document.body.addEventListener('htmx:beforeRequest', function () {
    const box = document.getElementById('error');
    if (box) {
      box.textContent = '';
    }
  });

  /** 后端通过 HX-Trigger 触发的提示事件。 */
  document.body.addEventListener('toast', function (event) {
    const detail = event.detail;
    if (typeof detail === 'string') {
      showToast(detail, 'info');
      return;
    }
    const payload = detail || {};
    showToast(payload.message || '操作完成', payload.level || 'info');
  });

  /**
   * 所有 HTMX 写操作默认弹成功提示；后端已带 toast 事件时不重复弹出。
   */
  document.body.addEventListener('htmx:afterRequest', function (event) {
    const detail = event.detail || {};
    if (!detail.successful || !detail.xhr) {
      return;
    }
    const config = detail.requestConfig || {};
    const verb = String(config.verb || config.method || '').toLowerCase();
    if (['post', 'put', 'patch', 'delete'].indexOf(verb) === -1) {
      return;
    }
    if ((detail.xhr.getResponseHeader('HX-Trigger') || '').indexOf('toast') !== -1) {
      return;
    }
    const elt = detail.elt;
    const message = (elt && elt.getAttribute && elt.getAttribute('data-toast-success')) || '操作成功';
    showToast(message, 'success');
  });

  /** 网络层错误同样给出失败提示。 */
  document.body.addEventListener('htmx:sendError', function () {
    showToast('网络错误，请求未送达', 'error');
  });

  /** 重建或重试后立即刷新状态表与任务表，避免等下一次轮询。 */
  document.body.addEventListener('refreshIndex', function () {
    if (!window.htmx) {
      return;
    }
    window.htmx.ajax('GET', '/partials/status', '#status');
    const filter = document.getElementById('job-scope-filter');
    const scope = filter && filter.value ? '?scope=' + encodeURIComponent(filter.value) : '';
    window.htmx.ajax('GET', '/partials/jobs' + scope, '#jobs');
  });
})();
