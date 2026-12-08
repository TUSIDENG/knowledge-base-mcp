/**
 * Web 管理面的通用脚本：diff2html 渲染与 HTMX 错误提示。
 */
(function () {
  'use strict';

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
   * 在页面顶部展示 HTMX 请求错误。
   *
   * @param {CustomEvent} event htmx:responseError 事件。
   */
  function showError(event) {
    const box = document.getElementById('error');
    if (!box) {
      return;
    }
    const xhr = event.detail && event.detail.xhr;
    let message = (xhr && xhr.statusText) || '请求失败';
    try {
      const payload = JSON.parse(xhr.responseText);
      if (payload && payload.error) {
        message = payload.error;
      }
    } catch (error) {
      // 非 JSON 响应时保留状态文本。
    }
    box.textContent = message;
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
})();
