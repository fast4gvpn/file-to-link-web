(function () {
  const statusToast = document.querySelector("footer");
  let toastTimer = null;

  function showToast(msg) {
    if (!statusToast) return;
    statusToast.textContent = msg;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      statusToast.textContent = "";
    }, 2600);
  }

  async function copyText(text) {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        showToast("Đã sao chép liên kết!");
        return;
      }
    } catch (_) {}
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try {
      document.execCommand("copy");
      showToast("Đã sao chép liên kết!");
    } catch (_) {
      showToast("Không thể tự sao chép, hãy copy thủ công.");
    } finally {
      ta.remove();
    }
  }

  document.addEventListener("click", (e) => {
    const btn = e.target.closest(".copy-btn");
    if (!btn) return;
    const direct = btn.dataset.copy;
    const path = btn.dataset.copyPath;
    const value = direct || (path ? window.location.origin + path : "");
    if (value) copyText(value);
  });

  // Share page countdown
  const countdownEl = document.getElementById("expiry-countdown");
  if (countdownEl && countdownEl.dataset.expires) {
    const target = new Date(countdownEl.dataset.expires).getTime();
    function tick() {
      const diff = Math.floor((target - Date.now()) / 1000);
      if (diff <= 0) {
        countdownEl.textContent = "Đã hết hạn";
        return;
      }
      const d = Math.floor(diff / 86400);
      const h = Math.floor((diff % 86400) / 3600);
      const m = Math.floor((diff % 3600) / 60);
      const s = diff % 60;
      const parts = [];
      if (d) parts.push(`${d}d`);
      if (h || d) parts.push(`${h}h`);
      if (m || h || d) parts.push(`${m}m`);
      parts.push(`${s}s`);
      countdownEl.textContent = parts.join(" ");
    }
    tick();
    setInterval(tick, 1000);
  }

  // Upload portal logic
  const dropzone = document.getElementById("dropzone");
  const fileInput = document.getElementById("file-input");
  const pickBtn = document.getElementById("pick-files-btn");
  const queueEl = document.getElementById("upload-queue");
  const resultsEl = document.getElementById("upload-results");
  const pills = document.querySelectorAll(".ttl-pills .pill");
  const customTtlInput = document.getElementById("custom-ttl-min");

  if (!dropzone || !fileInput) return;

  let selectedTtl = 0;

  pills.forEach((pill) => {
    pill.addEventListener("click", () => {
      pills.forEach((p) => p.classList.remove("is-active"));
      pill.classList.add("is-active");
      selectedTtl = parseInt(pill.dataset.ttl || "0", 10) || 0;
      if (customTtlInput) customTtlInput.value = "";
    });
  });

  if (customTtlInput) {
    customTtlInput.addEventListener("input", () => {
      const mins = parseInt(customTtlInput.value, 10);
      if (!isNaN(mins) && mins >= 0) {
        pills.forEach((p) => p.classList.remove("is-active"));
        selectedTtl = mins * 60;
      }
    });
  }

  function escapeHtml(str) {
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatBytes(bytes) {
    const units = ["B", "KB", "MB", "GB", "TB"];
    let val = Number(bytes) || 0;
    let i = 0;
    while (val >= 1024 && i < units.length - 1) {
      val /= 1024;
      i++;
    }
    return i === 0 ? `${val} B` : `${val.toFixed(2)} ${units[i]}`;
  }

  function prependRecentRow(item) {
    const wrap = document.getElementById("recent-list-wrap");
    if (!wrap) return;
    let tbody = document.getElementById("recent-tbody");
    if (!tbody) {
      wrap.innerHTML = `
        <table aria-label="Danh sách tệp gần đây">
          <thead>
            <tr>
              <th>Tên tệp</th>
              <th class="size-col">Kích thước</th>
              <th class="count">Lượt tải</th>
              <th class="actions">Thao tác</th>
            </tr>
          </thead>
          <tbody id="recent-tbody"></tbody>
        </table>`;
      tbody = document.getElementById("recent-tbody");
    }
    const extRaw = item.name.includes(".") ? item.name.split(".").pop().toUpperCase() : "FILE";
    const ext = extRaw.length > 0 && extRaw.length <= 4 ? extRaw : "FILE";
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <th scope="row">
        <div class="filename">
          <span class="extension" aria-hidden="true">${escapeHtml(ext)}</span>
          <a href="${escapeHtml(item.share_url)}" class="file-link"><bdi>${escapeHtml(item.name)}</bdi></a>
        </div>
      </th>
      <td class="size-col">${escapeHtml(item.size_human)}</td>
      <td class="count">0<span> lượt tải</span></td>
      <td class="actions">
        <div>
          <button type="button" class="copy-btn" data-copy="${escapeHtml(item.download_url)}">Copy link</button>
          <a href="${escapeHtml(item.download_url)}" class="btn-dl">Tải về</a>
        </div>
      </td>`;
    tbody.prepend(tr);

    const activeEl = document.getElementById("stat-active");
    if (activeEl) {
      const cur = parseInt(activeEl.textContent, 10);
      if (!isNaN(cur)) activeEl.textContent = String(cur + 1);
    }
  }

  function renderResult(item) {
    resultsEl.hidden = false;
    const card = document.createElement("div");
    card.className = "result-card";
    const expiryLabel = item.expires_at
      ? `Hết hạn: ${new Date(item.expires_at).toLocaleString()}`
      : "Không hết hạn";
    card.innerHTML = `
      <div class="result-top">
        <span class="result-name">${escapeHtml(item.name)}</span>
        <span class="result-meta">${escapeHtml(item.size_human)} · ${escapeHtml(expiryLabel)}</span>
      </div>
      <div class="result-links">
        <input type="text" readonly value="${escapeHtml(item.download_url)}" aria-label="Direct download URL">
        <button type="button" class="primary copy-btn" data-copy="${escapeHtml(item.download_url)}">Copy Direct Link</button>
        <button type="button" class="btn-outline copy-btn" data-copy="${escapeHtml(item.share_url)}">Copy Share Page</button>
        <a href="${escapeHtml(item.share_url)}" class="btn-outline">Mở trang</a>
      </div>`;
    resultsEl.prepend(card);
    prependRecentRow(item);
  }

  function uploadSingleFile(file) {
    queueEl.hidden = false;
    const itemEl = document.createElement("div");
    itemEl.className = "queue-item";
    itemEl.innerHTML = `
      <div class="queue-head">
        <span>${escapeHtml(file.name)} (${escapeHtml(formatBytes(file.size))})</span>
        <span class="queue-pct">0%</span>
      </div>
      <div class="progress-track"><div class="progress-bar"></div></div>
      <div class="queue-error" hidden></div>`;
    queueEl.prepend(itemEl);

    const pctEl = itemEl.querySelector(".queue-pct");
    const barEl = itemEl.querySelector(".progress-bar");
    const errEl = itemEl.querySelector(".queue-error");

    const formData = new FormData();
    formData.append("file", file);
    formData.append("ttl", String(selectedTtl));

    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/upload", true);

    xhr.upload.onprogress = (ev) => {
      if (ev.lengthComputable) {
        const pct = Math.min(100, Math.round((ev.loaded / ev.total) * 100));
        barEl.style.width = `${pct}%`;
        pctEl.textContent = `${pct}%`;
      }
    };

    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        barEl.style.width = "100%";
        pctEl.textContent = "Hoàn tất";
        try {
          const data = JSON.parse(xhr.responseText);
          renderResult(data);
          showToast(`Tạo link thành công: ${data.name}`);
          setTimeout(() => itemEl.remove(), 1200);
        } catch (_) {
          errEl.textContent = "Phản hồi máy chủ không hợp lệ.";
          errEl.hidden = false;
        }
      } else {
        let msg = `Lỗi tải lên (HTTP ${xhr.status})`;
        try {
          const err = JSON.parse(xhr.responseText);
          if (err && err.detail) msg = err.detail;
        } catch (_) {}
        pctEl.textContent = "Thất bại";
        errEl.textContent = msg;
        errEl.hidden = false;
      }
    };

    xhr.onerror = () => {
      pctEl.textContent = "Lỗi mạng";
      errEl.textContent = "Không thể kết nối đến máy chủ.";
      errEl.hidden = false;
    };

    xhr.send(formData);
  }

  function handleFiles(fileList) {
    Array.from(fileList || []).forEach(uploadSingleFile);
    fileInput.value = "";
  }

  pickBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    fileInput.click();
  });
  dropzone.addEventListener("click", () => fileInput.click());
  dropzone.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      fileInput.click();
    }
  });
  fileInput.addEventListener("change", () => handleFiles(fileInput.files));

  ["dragenter", "dragover"].forEach((evt) => {
    dropzone.addEventListener(evt, (e) => {
      e.preventDefault();
      dropzone.classList.add("is-dragover");
    });
  });
  ["dragleave", "drop"].forEach((evt) => {
    dropzone.addEventListener(evt, (e) => {
      e.preventDefault();
      dropzone.classList.remove("is-dragover");
    });
  });
  dropzone.addEventListener("drop", (e) => {
    handleFiles(e.dataTransfer && e.dataTransfer.files);
  });
})();
