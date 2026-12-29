(function () {
  const statusToast = document.querySelector("footer");
  let toastTimer = null;

  function showToast(msg) {
    if (!statusToast) return;
    statusToast.textContent = msg;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      statusToast.textContent = "";
    }, 2800);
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
      showToast("Không thể tự sao chép, vui lòng sao chép thủ công.");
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

  // Đếm ngược thời gian hết hạn trên trang chia sẻ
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
      if (d) parts.push(`${d} ngày`);
      if (h || d) parts.push(`${h} giờ`);
      if (m || h || d) parts.push(`${m} phút`);
      parts.push(`${s} giây`);
      countdownEl.textContent = parts.join(" ");
    }
    tick();
    setInterval(tick, 1000);
  }

  // Tải tệp lên dạng phân mảnh (Chunked Upload - không giới hạn dung lượng)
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
    return i === 0 ? `${Math.round(val)} B` : `${val.toFixed(2)} ${units[i]}`;
  }

  function formatEta(seconds) {
    if (!isFinite(seconds) || seconds <= 0) return "";
    if (seconds < 60) return `còn ${Math.ceil(seconds)}s`;
    const m = Math.floor(seconds / 60);
    const s = Math.ceil(seconds % 60);
    if (m < 60) return `còn ${m}p ${s}s`;
    const h = Math.floor(m / 60);
    return `còn ${h}g ${m % 60}p`;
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
    const extRaw = item.name.includes(".") ? item.name.split(".").pop().toUpperCase() : "TỆP";
    const ext = extRaw.length > 0 && extRaw.length <= 4 ? extRaw : "TỆP";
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
          <button type="button" class="copy-btn" data-copy="${escapeHtml(item.download_url)}">Sao chép</button>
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
      ? `Hết hạn: ${new Date(item.expires_at).toLocaleString("vi-VN")}`
      : "Không hết hạn";
    card.innerHTML = `
      <div class="result-top">
        <span class="result-name">${escapeHtml(item.name)}</span>
        <span class="result-meta">${escapeHtml(item.size_human)} · ${escapeHtml(expiryLabel)}</span>
      </div>
      <div class="result-links">
        <input type="text" readonly value="${escapeHtml(item.download_url)}" aria-label="Đường dẫn tải trực tiếp">
        <button type="button" class="primary copy-btn" data-copy="${escapeHtml(item.download_url)}">Sao chép link tải</button>
        <button type="button" class="btn-outline copy-btn" data-copy="${escapeHtml(item.share_url)}">Sao chép trang chia sẻ</button>
        <a href="${escapeHtml(item.share_url)}" class="btn-outline">Mở trang</a>
      </div>`;
    resultsEl.prepend(card);
    prependRecentRow(item);
  }

  function sendChunkXHR(url, blob, onProgress, state) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      state.activeXhr = xhr;
      xhr.open("POST", url, true);
      xhr.setRequestHeader("Content-Type", "application/octet-stream");
      xhr.upload.onprogress = (ev) => {
        if (ev.lengthComputable && onProgress) {
          onProgress(ev.loaded);
        }
      };
      xhr.onload = () => {
        state.activeXhr = null;
        if (xhr.status >= 200 && xhr.status < 300) {
          resolve();
        } else {
          let detail = `Lỗi máy chủ (HTTP ${xhr.status})`;
          try {
            const parsed = JSON.parse(xhr.responseText);
            if (parsed && parsed.detail) detail = parsed.detail;
          } catch (_) {}
          reject(new Error(detail));
        }
      };
      xhr.onerror = () => {
        state.activeXhr = null;
        reject(new Error("Mất kết nối mạng khi gửi phân mảnh."));
      };
      xhr.onabort = () => {
        state.activeXhr = null;
        reject(new Error("CANCELLED"));
      };
      xhr.send(blob);
    });
  }

  async function uploadSingleFile(file) {
    queueEl.hidden = false;
    const itemEl = document.createElement("div");
    itemEl.className = "queue-item";
    itemEl.innerHTML = `
      <div class="queue-head">
        <span>${escapeHtml(file.name)} (${escapeHtml(formatBytes(file.size))})</span>
        <span style="display:flex;align-items:center;gap:10px;">
          <span class="queue-pct">Đang khởi tạo...</span>
          <button type="button" class="danger cancel-upload-btn" style="min-height:28px;min-width:28px;padding:0 8px;">Hủy</button>
        </span>
      </div>
      <div class="progress-track"><div class="progress-bar"></div></div>
      <div class="queue-error" hidden></div>`;
    queueEl.prepend(itemEl);

    const pctEl = itemEl.querySelector(".queue-pct");
    const barEl = itemEl.querySelector(".progress-bar");
    const errEl = itemEl.querySelector(".queue-error");
    const cancelBtn = itemEl.querySelector(".cancel-upload-btn");

    const state = { cancelled: false, activeXhr: null, uploadId: null };

    cancelBtn.addEventListener("click", async () => {
      state.cancelled = true;
      cancelBtn.disabled = true;
      if (state.activeXhr) state.activeXhr.abort();
      if (state.uploadId) {
        fetch(`/api/upload/${state.uploadId}`, { method: "DELETE" }).catch(() => {});
      }
      pctEl.textContent = "Đã hủy";
      setTimeout(() => itemEl.remove(), 1200);
    });

    try {
      const initRes = await fetch("/api/upload/init", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          filename: file.name,
          size: file.size,
          ttl: selectedTtl,
        }),
      });
      const initData = await initRes.json().catch(() => ({}));
      if (!initRes.ok) {
        throw new Error(initData.detail || `Không thể khởi tạo phiên tải lên (HTTP ${initRes.status})`);
      }

      const { upload_id, chunk_size, total_chunks } = initData;
      state.uploadId = upload_id;
      const startedAt = Date.now();
      let uploadedBase = 0;

      for (let part = 1; part <= total_chunks; part++) {
        if (state.cancelled) return;
        const start = (part - 1) * chunk_size;
        const end = Math.min(file.size, start + chunk_size);
        const chunkBlob = file.slice(start, end);

        let attempts = 0;
        while (true) {
          if (state.cancelled) return;
          try {
            await sendChunkXHR(
              `/api/upload/chunk/${upload_id}?part_number=${part}`,
              chunkBlob,
              (loadedInPart) => {
                const totalSent = Math.min(file.size, uploadedBase + loadedInPart);
                const pct = Math.min(99, Math.round((totalSent / file.size) * 100));
                const elapsedSec = Math.max(0.2, (Date.now() - startedAt) / 1000);
                const speed = totalSent / elapsedSec;
                const eta = speed > 0 ? (file.size - totalSent) / speed : 0;
                barEl.style.width = `${pct}%`;
                pctEl.textContent = `${pct}% · ${formatBytes(totalSent)}/${formatBytes(file.size)} · ${formatBytes(speed)}/s ${formatEta(eta)}`;
              },
              state
            );
            break;
          } catch (chunkErr) {
            if (state.cancelled || chunkErr.message === "CANCELLED") return;
            attempts += 1;
            if (attempts >= 3) throw chunkErr;
            pctEl.textContent = `Thử lại phân mảnh ${part}/${total_chunks} (lần ${attempts + 1})...`;
            await new Promise((r) => setTimeout(r, 1000 * attempts));
          }
        }
        uploadedBase = end;
      }

      if (state.cancelled) return;
      pctEl.textContent = "Đang hoàn tất tệp...";
      barEl.style.width = "100%";

      const compRes = await fetch(`/api/upload/complete/${upload_id}`, {
        method: "POST",
      });
      const compData = await compRes.json().catch(() => ({}));
      if (!compRes.ok) {
        throw new Error(compData.detail || `Không thể hoàn tất tệp (HTTP ${compRes.status})`);
      }

      cancelBtn.remove();
      pctEl.textContent = "Hoàn tất";
      renderResult(compData);
      showToast(`Tạo liên kết thành công: ${compData.name}`);
      setTimeout(() => itemEl.remove(), 1400);
    } catch (err) {
      if (state.cancelled || (err && err.message === "CANCELLED")) return;
      if (state.uploadId) {
        fetch(`/api/upload/${state.uploadId}`, { method: "DELETE" }).catch(() => {});
      }
      pctEl.textContent = "Thất bại";
      errEl.textContent = (err && err.message) || "Đã xảy ra lỗi khi tải tệp lên.";
      errEl.hidden = false;
    }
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
