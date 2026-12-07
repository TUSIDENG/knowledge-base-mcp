function cell(row, value, className = '') {
  const element = document.createElement('td');
  element.textContent = value ?? '';
  element.className = className;
  row.appendChild(element);
  return element;
}

async function request(url, options) {
  const response = await fetch(url, options);
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || response.statusText);
  return payload;
}

async function reindex(kbId) {
  await request(`/api/kbs/${encodeURIComponent(kbId)}/reindex`, {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({full: false})
  });
  await refresh();
}

async function retry(jobId) {
  await request(`/api/jobs/${encodeURIComponent(jobId)}/retry`, {method: 'POST'});
  await refresh();
}

async function refresh() {
  const error = document.getElementById('error');
  try {
    const statuses = await Promise.all(kbs.map(kb => request(`/api/kbs/${kb.kb_id}/index-status`)));
    const body = document.getElementById('kbs');
    body.textContent = '';
    for (const status of statuses) {
      const row = document.createElement('tr');
      cell(row, status.kb_id); cell(row, status.status);
      cell(row, status.observed_rev, 'rev'); cell(row, status.indexed_rev, 'rev');
      cell(row, `${status.dirty} ${status.dirty_paths.join(', ')}`); cell(row, status.active_jobs);
      cell(row, status.last_error);
      const action = cell(row, ''); const button = document.createElement('button');
      button.textContent = '增量重建';
      button.onclick = () => reindex(status.kb_id).catch(exc => { error.textContent = exc.message; });
      action.appendChild(button); body.appendChild(row);
    }
    const jobs = await request('/api/jobs?limit=100');
    const jobBody = document.getElementById('jobs'); jobBody.textContent = '';
    for (const job of jobs.jobs) {
      const row = document.createElement('tr');
      cell(row, job.job_id); cell(row, `${job.kb_id} / ${job.ref}`); cell(row, job.status);
      cell(row, `${job.attempt} / ${job.max_attempts}`); cell(row, job.source); cell(row, job.error);
      const action = cell(row, '');
      if (job.status === 'failed' || job.status === 'retry_wait') {
        const button = document.createElement('button'); button.textContent = '重试';
        button.onclick = () => retry(job.job_id).catch(exc => { error.textContent = exc.message; });
        action.appendChild(button);
      }
      jobBody.appendChild(row);
    }
    error.textContent = '';
  } catch (exc) { error.textContent = exc.message; }
}

refresh(); setInterval(refresh, 3000);
