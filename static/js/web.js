(function () {
  const statusToast = document.querySelector("footer");
  const netPill = document.getElementById("net-status-pill");
  let toastTimer = null;

  function showToast(msg) {
    if (!statusToast) return;
    statusToast.textContent = msg;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      statusToast.textContent = "";
    }, 3200);
  }

  function updateNetworkIndicator(online) {
    if (!netPill) return;
    netPill.hidden = false;
    if (online) {
      netPill.textContent = "Trực tuyến";
      netPill.className = "net-pill net-online";
    } else {
      netPill.textContent = "Mất mạng — chờ tự nối lại";
      netPill.className = "net-pill net-offline";
    }
  }
  updateNetworkIndicator(navigator.onLine);
  window.addEventListener("online", () => {
    updateNetworkIndicator(true);
    showToast("Đã có mạng trở lại — tự động tiếp tục tải lên!");
  });
  window.addEventListener("offline", () => {
    updateNetworkIndicator(false);
    showToast("Mất kết nối mạng — đã tạm dừng, sẽ tự nối lại khi có mạng.");
  });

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

  // ==========================================
  // View Mode Switcher (List / Grid)
  // ==========================================
  const filesContainer = document.getElementById("vault-files-container");
  const viewBtns = document.querySelectorAll(".view-mode-btn");
  if (filesContainer && viewBtns.length) {
    const savedView = localStorage.getItem("teledrive-view") || "list";
    function applyView(mode) {
      filesContainer.classList.toggle("view-grid", mode === "grid");
      filesContainer.classList.toggle("view-list", mode !== "grid");
      viewBtns.forEach((b) => b.classList.toggle("is-active", b.dataset.view === mode));
      try { localStorage.setItem("teledrive-view", mode); } catch (_) {}
    }
    applyView(savedView);
    viewBtns.forEach((b) => b.addEventListener("click", () => applyView(b.dataset.view)));
  }

  // ==========================================
  // Admin Vault: Create/Delete Folder, Edit Modal, Pin, Bulk Delete
  // ==========================================
  const newFolderForm = document.getElementById("new-folder-form");
  if (newFolderForm) {
    newFolderForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const input = document.getElementById("new-folder-input");
      const name = input.value.trim();
      if (!name) return;
      try {
        const res = await fetch("/admin/folders", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || "Không thể tạo thư mục.");
        showToast(`Đã tạo thư mục "${data.name}"`);
        window.location.reload();
      } catch (err) {
        showToast(err.message);
      }
    });
  }

  // Bulk select bar
  const selectAllChk = document.getElementById("select-all-files");
  const bulkBar = document.getElementById("bulk-bar");
  const bulkCountEl = document.getElementById("bulk-count");
  const bulkClearBtn = document.getElementById("bulk-clear-btn");
  const bulkDeleteBtn = document.getElementById("bulk-delete-btn");

  function syncBulkBar() {
    if (!bulkBar) return;
    const checked = document.querySelectorAll(".file-select-chk:checked");
    bulkCountEl.textContent = String(checked.length);
    bulkBar.hidden = checked.length === 0;
  }

  if (selectAllChk) {
    selectAllChk.addEventListener("change", () => {
      document.querySelectorAll(".file-select-chk").forEach((c) => {
        c.checked = selectAllChk.checked;
      });
      syncBulkBar();
    });
  }
  document.addEventListener("change", (e) => {
    if (e.target.classList && e.target.classList.contains("file-select-chk")) {
      syncBulkBar();
    }
  });
  if (bulkClearBtn) {
    bulkClearBtn.addEventListener("click", () => {
      document.querySelectorAll(".file-select-chk").forEach((c) => { c.checked = false; });
      if (selectAllChk) selectAllChk.checked = false;
      syncBulkBar();
    });
  }
  if (bulkDeleteBtn) {
    bulkDeleteBtn.addEventListener("click", async () => {
      const ids = Array.from(document.querySelectorAll(".file-select-chk:checked")).map((c) => c.value);
      if (!ids.length) return;
      if (!window.confirm(`Xóa vĩnh viễn ${ids.length} tệp đã chọn?`)) return;
      bulkDeleteBtn.disabled = true;
      bulkDeleteBtn.textContent = "Đang xóa...";
      try {
        const res = await fetch("/api/files/bulk-delete", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ file_ids: ids }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || "Không thể xóa hàng loạt.");
        showToast(`Đã xóa ${data.count} tệp!`);
        window.location.reload();
      } catch (err) {
        showToast(err.message);
        bulkDeleteBtn.disabled = false;
        bulkDeleteBtn.textContent = "Xóa đã chọn";
      }
    });
  }

  // Edit File Modal
  const editDialog = document.getElementById("edit-file-dialog");
  const editForm = document.getElementById("edit-file-form");
  const editCancelBtn = document.getElementById("edit-cancel-btn");
  if (editCancelBtn && editDialog) {
    editCancelBtn.addEventListener("click", () => editDialog.close());
  }
  if (editForm && editDialog) {
    editForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const fid = document.getElementById("edit-file-id").value;
      try {
        const res = await fetch(`/api/files/${fid}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            name: document.getElementById("edit-file-name").value.trim(),
            folder: document.getElementById("edit-file-folder").value,
            note: document.getElementById("edit-file-note").value.trim(),
            is_public: document.getElementById("edit-file-public").checked,
          }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || "Không thể lưu thay đổi.");
        editDialog.close();
        showToast("Đã cập nhật thông tin tệp!");
        window.location.reload();
      } catch (err) {
        showToast(err.message);
      }
    });
  }

  // Global delegated click actions (Copy, Delete Own, Folder Delete, Pin, Edit)
  document.addEventListener("click", async (e) => {
    const copyBtn = e.target.closest(".copy-btn");
    if (copyBtn) {
      const direct = copyBtn.dataset.copy;
      const path = copyBtn.dataset.copyPath;
      const value = direct || (path ? window.location.origin + path : "");
      if (value) copyText(value);
      return;
    }

    const folderDel = e.target.closest(".folder-del-btn");
    if (folderDel) {
      const fname = folderDel.dataset.folderDel;
      if (!window.confirm(`Xóa thư mục "${fname}"? Các tệp bên trong sẽ được giữ nguyên và chuyển về "Mặc định".`)) return;
      try {
        const res = await fetch(`/admin/folders/${encodeURIComponent(fname)}`, { method: "DELETE" });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || "Không thể xóa thư mục.");
        showToast(`Đã xóa thư mục "${fname}"`);
        window.location.href = "/admin/";
      } catch (err) {
        showToast(err.message);
      }
      return;
    }

    const pinBtn = e.target.closest(".pin-file-btn");
    if (pinBtn) {
      const fid = pinBtn.dataset.fileId;
      const nextPinned = pinBtn.dataset.pinned !== "1";
      pinBtn.disabled = true;
      try {
        const res = await fetch(`/api/files/${fid}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ pinned: nextPinned }),
        });
        if (!res.ok) throw new Error("Không thể cập nhật ghim.");
        window.location.reload();
      } catch (err) {
        showToast(err.message);
        pinBtn.disabled = false;
      }
      return;
    }

    const editBtn = e.target.closest(".edit-file-btn");
    if (editBtn && editDialog) {
      document.getElementById("edit-file-id").value = editBtn.dataset.fileId;
      document.getElementById("edit-file-name").value = editBtn.dataset.name || "";
      document.getElementById("edit-file-folder").value = editBtn.dataset.folder || "Mặc định";
      document.getElementById("edit-file-note").value = editBtn.dataset.note || "";
      document.getElementById("edit-file-public").checked = editBtn.dataset.public === "1";
      editDialog.showModal();
      return;
    }

    const delBtn = e.target.closest(".delete-own-btn");
    if (delBtn) {
      const fid = delBtn.dataset.fileId;
      const fname = delBtn.dataset.fileName || "tệp này";
      if (!fid || !window.confirm(`Xóa vĩnh viễn "${fname}"?`)) return;
      delBtn.disabled = true;
      delBtn.textContent = "Đang xóa...";
      try {
        const res = await fetch(`/api/files/${fid}`, { method: "DELETE" });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || "Không thể xóa tệp.");
        const row = delBtn.closest("[data-file-row]");
        if (row) row.remove();
        const activeEl = document.getElementById("stat-active");
        if (activeEl) {
          const cur = parseInt(activeEl.textContent, 10);
          if (!isNaN(cur) && cur > 0) activeEl.textContent = String(cur - 1);
        }
        showToast("Đã xóa tệp thành công!");
      } catch (err) {
        showToast(err.message);
        delBtn.disabled = false;
        delBtn.textContent = "Xóa";
      }
    }
  });

  // ==========================================
  // Telegram Account Login (/login)
  // ==========================================
  const formPhone = document.getElementById("tg-step-phone");
  const formCode = document.getElementById("tg-step-code");
  const form2fa = document.getElementById("tg-step-2fa");
  const authErr = document.getElementById("tg-auth-error");

  if (formPhone && formCode && form2fa) {
    let loginToken = "";
    const authMode = formPhone.dataset.authMode || "user";
    const successRedirect = authMode === "admin" ? "/admin/telegram" : "/";

    function showAuthError(msg) {
      if (!authErr) return;
      authErr.hidden = !msg;
      authErr.textContent = msg || "";
    }

    formPhone.addEventListener("submit", async (e) => {
      e.preventDefault();
      showAuthError("");
      const btn = document.getElementById("btn-send-code");
      btn.disabled = true;
      btn.textContent = "Đang gửi mã...";
      const apiIdEl = document.getElementById("tg-api-id");
      const apiHashEl = document.getElementById("tg-api-hash");
      const phoneEl = document.getElementById("tg-phone");
      try {
        const res = await fetch("/api/tg/auth/send-code", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            mode: authMode,
            api_id: apiIdEl ? apiIdEl.value.trim() : "",
            api_hash: apiHashEl ? apiHashEl.value.trim() : "",
            phone: phoneEl ? phoneEl.value.trim() : "",
          }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || "Không thể gửi mã xác thực.");
        loginToken = data.login_token;
        formPhone.hidden = true;
        formCode.hidden = false;
        showToast("Đã gửi mã xác thực tới ứng dụng Telegram của bạn!");
      } catch (err) {
        showAuthError(err.message);
      } finally {
        btn.disabled = false;
        btn.textContent = "Gửi mã xác thực Telegram";
      }
    });

    const backBtn = document.getElementById("btn-back-phone");
    if (backBtn) {
      backBtn.addEventListener("click", () => {
        showAuthError("");
        formCode.hidden = true;
        form2fa.hidden = true;
        formPhone.hidden = false;
      });
    }

    formCode.addEventListener("submit", async (e) => {
      e.preventDefault();
      showAuthError("");
      const btn = document.getElementById("btn-verify-code");
      btn.disabled = true;
      btn.textContent = "Đang xác nhận...";
      const code = document.getElementById("tg-code").value.trim();
      try {
        const res = await fetch("/api/tg/auth/verify-code", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ mode: authMode, login_token: loginToken, code }),
        });
        const data = await res.json().catch(() => ({}));
        if (data.need_2fa) {
          formCode.hidden = true;
          form2fa.hidden = false;
          showToast("Vui lòng nhập mật khẩu 2FA Telegram.");
          return;
        }
        if (!res.ok || !data.ok) throw new Error(data.detail || "Mã xác thực không đúng.");
        showToast("Kết nối tài khoản Telegram thành công!");
        window.location.href = successRedirect;
      } catch (err) {
        showAuthError(err.message);
      } finally {
        btn.disabled = false;
        btn.textContent = authMode === "admin" ? "Xác nhận kết nối" : "Xác nhận đăng nhập";
      }
    });

    form2fa.addEventListener("submit", async (e) => {
      e.preventDefault();
      showAuthError("");
      const btn = document.getElementById("btn-verify-2fa");
      btn.disabled = true;
      btn.textContent = "Đang xác thực 2FA...";
      const password = document.getElementById("tg-2fa").value;
      try {
        const res = await fetch("/api/tg/auth/verify-2fa", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ mode: authMode, login_token: loginToken, password }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok) throw new Error(data.detail || "Mật khẩu 2FA không đúng.");
        showToast("Kết nối tài khoản Telegram thành công!");
        window.location.href = successRedirect;
      } catch (err) {
        showAuthError(err.message);
      } finally {
        btn.disabled = false;
        btn.textContent = authMode === "admin" ? "Hoàn tất kết nối" : "Hoàn tất đăng nhập";
      }
    });
  }

  // Telegram Logout & Dual Storage Channel Picker & 1-Click Channel Creator
  const tgLogoutBtn = document.getElementById("btn-tg-logout");
  if (tgLogoutBtn) {
    tgLogoutBtn.addEventListener("click", async () => {
      const mode = tgLogoutBtn.dataset.tgMode || "user";
      const msg = mode === "admin"
        ? "Ngắt kết nối tài khoản Telegram chủ khỏi TeleDrive?"
        : "Đăng xuất khỏi kho Telegram cá nhân trên trình duyệt này?";
      if (!window.confirm(msg)) return;
      tgLogoutBtn.disabled = true;
      await fetch("/api/tg/logout", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode }),
      }).catch(() => {});
      window.location.href = mode === "admin" ? "/admin/telegram" : "/";
    });
  }

  const loadDialogsBtn = document.getElementById("btn-load-dialogs");
  const adminStorageSel = document.getElementById("admin-storage-select");
  const userStorageSel = document.getElementById("user-storage-select");
  const browseChatSel = document.getElementById("browse-chat-select");
  const adminTgConfig = document.getElementById("admin-tg-config");

  async function refreshDialogsList(mode) {
    if (loadDialogsBtn) {
      loadDialogsBtn.disabled = true;
      loadDialogsBtn.textContent = "Đang tải kênh...";
    }
    try {
      const res = await fetch(`/api/tg/dialogs?mode=${encodeURIComponent(mode)}`);
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || "Không thể tải danh sách kênh.");

      function populate(selectEl, currentId) {
        if (!selectEl) return;
        selectEl.innerHTML = "";
        (data.targets || []).forEach((t) => {
          const opt = document.createElement("option");
          opt.value = t.id;
          const prefix = t.type === "channel" ? "[Kênh] " : (t.type === "group" ? "[Nhóm] " : "");
          opt.textContent = prefix + t.title;
          opt.dataset.rawTitle = t.title;
          if (String(t.id) === String(currentId)) opt.selected = true;
          selectEl.appendChild(opt);
        });
        selectEl.hidden = false;
      }

      populate(adminStorageSel, data.admin_current_id);
      populate(userStorageSel, data.user_current_id);
      populate(browseChatSel, data.admin_current_id);

      if (loadDialogsBtn) {
        loadDialogsBtn.textContent = mode === "admin" ? "Làm mới danh sách kênh" : "Đổi kênh lưu";
      }
    } catch (err) {
      showToast(err.message);
      if (loadDialogsBtn) loadDialogsBtn.textContent = "Tải danh sách kênh";
    } finally {
      if (loadDialogsBtn) loadDialogsBtn.disabled = false;
    }
  }

  if (loadDialogsBtn && (adminStorageSel || userStorageSel)) {
    const mode = loadDialogsBtn.dataset.tgMode || "admin";
    loadDialogsBtn.addEventListener("click", () => refreshDialogsList(mode));

    if (adminTgConfig && adminTgConfig.dataset.autoLoadDialogs === "1") {
      refreshDialogsList("admin");
    }

    [adminStorageSel, userStorageSel].forEach((sel) => {
      if (!sel) return;
      sel.addEventListener("change", async () => {
        const opt = sel.options[sel.selectedIndex];
        if (!opt) return;
        const scope = sel.dataset.storageScope || "admin";
        const selMode = sel.dataset.tgMode || mode;
        const cleanTitle = opt.dataset.rawTitle || opt.textContent;
        try {
          const res = await fetch("/api/tg/storage", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ mode: selMode, scope, chat_id: opt.value, title: cleanTitle }),
          });
          const data = await res.json().catch(() => ({}));
          if (!res.ok) throw new Error(data.detail || "Không thể lưu kênh mới.");
          const targetLabel = document.getElementById(
            scope === "user" ? "current-user-storage" : "current-admin-storage"
          );
          if (targetLabel) targetLabel.textContent = data.title;
          showToast(`Đã chuyển kho lưu trữ sang: ${data.title}`);
        } catch (err) {
          showToast(err.message);
        }
      });
    });
  }

  // 1-Click Create Private Channel on Telegram
  document.querySelectorAll(".inline-create-channel").forEach((form) => {
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const input = form.querySelector("input");
      const btn = form.querySelector("button");
      const title = (input.value || "").trim();
      if (!title) return;
      const scope = form.dataset.createScope || "admin";
      const mode = form.dataset.tgMode || "admin";
      btn.disabled = true;
      btn.textContent = "Đang tạo...";
      try {
        const res = await fetch("/api/tg/create-channel", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ mode, scope, title }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || "Không thể tạo kênh mới.");
        input.value = "";
        const targetLabel = document.getElementById(
          scope === "user" ? "current-user-storage" : "current-admin-storage"
        );
        if (targetLabel && data.channel) targetLabel.textContent = data.channel.title;
        showToast(`Đã tạo kênh riêng "${data.channel.title}" và chọn làm kho lưu trữ!`);
        await refreshDialogsList(mode);
      } catch (err) {
        showToast(err.message);
      } finally {
        btn.disabled = false;
        btn.textContent = "Tạo kênh";
      }
    });
  });

  // Local device upload history (for public user home page)
  const LOCAL_HISTORY_KEY = "teledrive-local-uploads";
  const localHistorySection = document.getElementById("local-history-section");
  const localHistoryList = document.getElementById("local-history-list");
  const clearLocalHistoryBtn = document.getElementById("btn-clear-local-history");

  function loadLocalHistory() {
    try {
      return JSON.parse(localStorage.getItem(LOCAL_HISTORY_KEY) || "[]");
    } catch (_) {
      return [];
    }
  }
  function saveLocalHistory(items) {
    try {
      localStorage.setItem(LOCAL_HISTORY_KEY, JSON.stringify(items.slice(0, 30)));
    } catch (_) {}
  }
  function renderLocalHistory() {
    if (!localHistorySection || !localHistoryList) return;
    const items = loadLocalHistory();
    if (!items.length) {
      localHistorySection.hidden = true;
      return;
    }
    localHistorySection.hidden = false;
    localHistoryList.innerHTML = items
      .map((item) => `
        <article class="file-card cat-${escapeHtml(item.category || "other")}">
          <div class="file-main">
            <span class="extension ext-${escapeHtml(item.category || "other")}">${escapeHtml(item.ext || "TỆP")}</span>
            <div class="file-meta-col">
              <div class="file-title-line"><a href="${escapeHtml(item.share_url)}" class="file-link"><bdi>${escapeHtml(item.name)}</bdi></a></div>
              <div class="file-sub">
                <span class="cat-chip cat-${escapeHtml(item.category || "other")}">${escapeHtml(item.category_label || "Khác")}</span>
                <span>${escapeHtml(item.size_human || "")}</span>
              </div>
            </div>
          </div>
          <div class="file-ops">
            <button type="button" class="primary copy-btn" data-copy="${escapeHtml(item.download_url)}">Copy link tải</button>
            <a href="${escapeHtml(item.share_url)}" class="btn-outline">Mở trang</a>
          </div>
        </article>`)
      .join("");
  }
  renderLocalHistory();
  if (clearLocalHistoryBtn) {
    clearLocalHistoryBtn.addEventListener("click", () => {
      saveLocalHistory([]);
      renderLocalHistory();
      showToast("Đã xóa lịch sử trên trình duyệt này.");
    });
  }

  const loadTgFilesBtn = document.getElementById("btn-load-tg-files");
  const tgFilesWrap = document.getElementById("tg-files-wrap");
  if (loadTgFilesBtn && tgFilesWrap) {
    loadTgFilesBtn.addEventListener("click", async () => {
      const mode = loadTgFilesBtn.dataset.tgMode || "admin";
      const chosenChat = browseChatSel ? browseChatSel.value : "";
      loadTgFilesBtn.disabled = true;
      loadTgFilesBtn.textContent = "Đang tải từ Telegram...";
      try {
        const url = `/api/tg/messages?mode=${encodeURIComponent(mode)}&limit=30` + (chosenChat ? `&chat_id=${encodeURIComponent(chosenChat)}` : "");
        const res = await fetch(url);
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || "Không thể tải tệp từ Telegram.");
        const files = data.files || [];
        if (!files.length) {
          tgFilesWrap.innerHTML = `<p class="empty">Không tìm thấy tệp nào trong kênh đã chọn.</p>`;
        } else {
          const rows = files
            .map((f) => {
              const extRaw = f.name.includes(".") ? f.name.split(".").pop().toUpperCase() : "TỆP";
              const ext = extRaw.length > 0 && extRaw.length <= 4 ? extRaw : "TỆP";
              return `
                <tr>
                  <th scope="row"><div class="filename"><span class="extension">${escapeHtml(ext)}</span><bdi>${escapeHtml(f.name)}</bdi></div></th>
                  <td class="size-col">${escapeHtml(f.size_human)}</td>
                  <td class="actions"><div><button type="button" class="primary import-tg-btn" data-tg-mode="${escapeHtml(mode)}" data-msg-id="${f.message_id}" data-chat-id="${escapeHtml(f.chat_id)}" data-name="${escapeHtml(f.name)}" data-size="${f.size}">Tạo link chia sẻ</button></div></td>
                </tr>`;
            })
            .join("");
          tgFilesWrap.innerHTML = `<table><thead><tr><th>Tên tệp</th><th class="size-col">Kích thước</th><th class="actions">Thao tác</th></tr></thead><tbody>${rows}</tbody></table>`;
        }
      } catch (err) {
        showToast(err.message);
      } finally {
        loadTgFilesBtn.disabled = false;
        loadTgFilesBtn.textContent = "Tải danh sách tệp";
      }
    });

    tgFilesWrap.addEventListener("click", async (e) => {
      const btn = e.target.closest(".import-tg-btn");
      if (!btn) return;
      const mode = btn.dataset.tgMode || "admin";
      btn.disabled = true;
      btn.textContent = "Đang tạo...";
      try {
        const res = await fetch("/api/tg/import", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            mode,
            message_id: parseInt(btn.dataset.msgId, 10),
            chat_id: btn.dataset.chatId,
            name: btn.dataset.name,
            size: parseInt(btn.dataset.size, 10),
            ttl: selectedTtl || 0,
          }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || "Không thể tạo liên kết.");
        btn.textContent = "Đã tạo link";
        copyText(data.download_url);
        showToast(`Đã nhập vào Kho Admin & sao chép link: ${data.name}`);
      } catch (err) {
        showToast(err.message);
        btn.disabled = false;
        btn.textContent = "Tạo link chia sẻ";
      }
    });
  }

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
      if (d) parts.push(`${d} ngày`);
      if (h || d) parts.push(`${h} giờ`);
      if (m || h || d) parts.push(`${m} phút`);
      parts.push(`${s} giây`);
      countdownEl.textContent = parts.join(" ");
    }
    tick();
    setInterval(tick, 1000);
  }

  // ==========================================
  // RESUMABLE CHUNKED UPLOAD ENGINE
  // (Auto-Pause on Offline + Auto-Resume on Online + Manual Pause/Resume)
  // ==========================================
  let selectedTtl = 0;
  const uploadPanel = document.querySelector(".upload-panel");
  const uploadSpace = uploadPanel ? (uploadPanel.dataset.uploadSpace || "user") : "user";
  const dropzone = document.getElementById("dropzone");
  const fileInput = document.getElementById("file-input");
  const pickBtn = document.getElementById("pick-files-btn");
  const queueEl = document.getElementById("upload-queue");
  const resultsEl = document.getElementById("upload-results");
  const pills = document.querySelectorAll(".ttl-pills .pill");
  const customTtlInput = document.getElementById("custom-ttl-min");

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

  function renderResult(item) {
    if (!resultsEl) return;
    resultsEl.hidden = false;
    const card = document.createElement("div");
    card.className = "result-card";
    const expiryLabel = item.expires_at
      ? `Hết hạn: ${new Date(item.expires_at).toLocaleString("vi-VN")}`
      : "Vĩnh viễn";
    const storageTag = item.backend === "telegram" ? "Telegram Cloud" : (item.backend || "").toUpperCase();
    const visTag = item.is_public === false ? "Riêng tư" : "Công khai";
    card.innerHTML = `
      <div class="result-top">
        <span class="result-name">${escapeHtml(item.name)}</span>
        <span class="result-meta">${escapeHtml(item.size_human)} · ${escapeHtml(item.category_label || "")} · ${escapeHtml(storageTag)} · ${visTag} · ${escapeHtml(expiryLabel)}</span>
      </div>
      <div class="result-links">
        <input type="text" readonly value="${escapeHtml(item.download_url)}" aria-label="Đường dẫn tải trực tiếp">
        <button type="button" class="primary copy-btn" data-copy="${escapeHtml(item.download_url)}">Copy link tải</button>
        <button type="button" class="btn-outline copy-btn" data-copy="${escapeHtml(item.share_url)}">Trang chia sẻ</button>
        <a href="${escapeHtml(item.share_url)}" class="btn-outline">Mở xem</a>
      </div>`;
    resultsEl.prepend(card);

    if (uploadSpace === "user" && localHistorySection) {
      const hist = loadLocalHistory().filter((x) => x.file_id !== item.file_id);
      hist.unshift(item);
      saveLocalHistory(hist);
      renderLocalHistory();
    }

    // Update counter & append live item to list if present
    const activeEl = document.getElementById("stat-active");
    if (activeEl) {
      const cur = parseInt(activeEl.textContent, 10);
      if (!isNaN(cur)) activeEl.textContent = String(cur + 1);
    }
    const emptyEl = document.getElementById("recent-empty");
    if (emptyEl) {
      setTimeout(() => window.location.reload(), 900);
      return;
    }
    const listWrap = document.getElementById("recent-tbody");
    if (listWrap) {
      const article = document.createElement("article");
      article.className = `file-card cat-${escapeHtml(item.category || "other")}`;
      article.dataset.fileRow = item.file_id;
      if (uploadSpace === "admin") {
        article.innerHTML = `
          <label class="chk-wrap"><input type="checkbox" class="file-select-chk" value="${escapeHtml(item.file_id)}"></label>
          <div class="file-main">
            <span class="extension ext-${escapeHtml(item.category || "other")}">${escapeHtml(item.ext || "TỆP")}</span>
            <div class="file-meta-col">
              <div class="file-title-line"><a href="${escapeHtml(item.share_url)}" class="file-link"><bdi>${escapeHtml(item.name)}</bdi></a></div>
              <div class="file-sub"><span class="cat-chip cat-${escapeHtml(item.category || "other")}">${escapeHtml(item.category_label || "Khác")}</span><span>0 lượt tải</span><span>Vừa xong</span></div>
            </div>
          </div>
          <div class="file-folder-col"><span class="folder-pill">${escapeHtml(item.folder || "Mặc định")}</span></div>
          <div class="file-size-col">${escapeHtml(item.size_human)}</div>
          <div class="file-vis-col">${item.is_public === false ? '<span class="vis-private">Riêng tư</span>' : '<span class="vis-public">Công khai</span>'}</div>
          <div class="file-ops">
            <button type="button" class="copy-btn" data-copy="${escapeHtml(item.download_url)}">Copy link</button>
            <button type="button" class="danger delete-own-btn" data-file-id="${escapeHtml(item.file_id)}" data-file-name="${escapeHtml(item.name)}">Xóa</button>
          </div>`;
      } else {
        article.innerHTML = `
          <div class="file-main">
            <span class="extension ext-${escapeHtml(item.category || "other")}">${escapeHtml(item.ext || "TỆP")}</span>
            <div class="file-meta-col">
              <div class="file-title-line"><a href="${escapeHtml(item.share_url)}" class="file-link"><bdi>${escapeHtml(item.name)}</bdi></a></div>
              <div class="file-sub"><span class="cat-chip cat-${escapeHtml(item.category || "other")}">${escapeHtml(item.category_label || "Khác")}</span><span>${escapeHtml(item.size_human)}</span><span>0 lượt tải</span></div>
            </div>
          </div>
          <div class="file-ops">
            <button type="button" class="copy-btn" data-copy="${escapeHtml(item.download_url)}">Sao chép</button>
            <a href="${escapeHtml(item.download_url)}" class="btn-outline">Tải về</a>
            <button type="button" class="danger delete-own-btn" data-file-id="${escapeHtml(item.file_id)}" data-file-name="${escapeHtml(item.name)}">Xóa</button>
          </div>`;
      }
      listWrap.prepend(article);
    }
  }

  if (!dropzone || !fileInput) return;

  async function waitUntilServerReachable(state) {
    while (!state.cancelled && !state.manualPaused) {
      if (navigator.onLine) {
        try {
          const ping = await fetch("/health", { cache: "no-store" });
          if (ping.ok) return true;
        } catch (_) {}
      }
      await new Promise((resolve) => {
        let done = false;
        const finish = () => {
          if (done) return;
          done = true;
          window.removeEventListener("online", finish);
          clearTimeout(timer);
          resolve();
        };
        const timer = setTimeout(finish, 3000);
        window.addEventListener("online", finish, { once: true });
      });
    }
    return false;
  }

  async function waitWhilePaused(state) {
    while (state.manualPaused && !state.cancelled) {
      await new Promise((r) => setTimeout(r, 300));
    }
  }

  function sendChunkXHR(url, blob, onProgress, state) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      state.activeXhr = xhr;
      xhr.open("POST", url, true);
      xhr.setRequestHeader("Content-Type", "application/octet-stream");
      xhr.timeout = 120000;
      xhr.upload.onprogress = (ev) => {
        if (ev.lengthComputable && onProgress) onProgress(ev.loaded);
      };
      xhr.onload = () => {
        state.activeXhr = null;
        if (xhr.status >= 200 && xhr.status < 300) {
          resolve();
        } else if (xhr.status >= 500 || xhr.status === 429 || xhr.status === 408) {
          const err = new Error(`Máy chủ bận (HTTP ${xhr.status})`);
          err.recoverable = true;
          reject(err);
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
        const err = new Error("Mất kết nối mạng");
        err.recoverable = true;
        reject(err);
      };
      xhr.ontimeout = () => {
        state.activeXhr = null;
        const err = new Error("Hết thời gian chờ phân mảnh");
        err.recoverable = true;
        reject(err);
      };
      xhr.onabort = () => {
        state.activeXhr = null;
        reject(new Error(state.cancelled ? "CANCELLED" : "PAUSED"));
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
        <div class="queue-controls">
          <span class="queue-pct">Đang khởi tạo...</span>
          <button type="button" class="btn-outline pause-upload-btn">Tạm dừng</button>
          <button type="button" class="danger cancel-upload-btn">Hủy</button>
        </div>
      </div>
      <div class="progress-track"><div class="progress-bar"></div></div>
      <div class="queue-error" hidden></div>`;
    queueEl.prepend(itemEl);

    const pctEl = itemEl.querySelector(".queue-pct");
    const barEl = itemEl.querySelector(".progress-bar");
    const errEl = itemEl.querySelector(".queue-error");
    const pauseBtn = itemEl.querySelector(".pause-upload-btn");
    const cancelBtn = itemEl.querySelector(".cancel-upload-btn");

    const folderSelect = document.getElementById("upload-folder-select");
    const visSelect = document.getElementById("upload-visibility-select");
    const noteInput = document.getElementById("upload-note-input");
    const chosenFolder = folderSelect ? folderSelect.value : "Mặc định";
    const chosenPublic = visSelect ? visSelect.value !== "false" : true;
    const chosenNote = noteInput ? noteInput.value.trim() : "";

    const fingerprint = `${file.name}|${file.size}|${file.lastModified}|${uploadSpace}|${chosenFolder}`;

    const state = {
      cancelled: false,
      manualPaused: false,
      activeXhr: null,
      uploadId: null,
    };

    pauseBtn.addEventListener("click", () => {
      state.manualPaused = !state.manualPaused;
      if (state.manualPaused) {
        pauseBtn.textContent = "Tiếp tục";
        barEl.classList.add("is-paused");
        pctEl.textContent = "Đã tạm dừng (bấm Tiếp tục để tải tiếp)";
        if (state.activeXhr) state.activeXhr.abort();
      } else {
        pauseBtn.textContent = "Tạm dừng";
        barEl.classList.remove("is-paused");
        pctEl.textContent = "Đang tiếp tục tải...";
      }
    });

    cancelBtn.addEventListener("click", async () => {
      state.cancelled = true;
      cancelBtn.disabled = true;
      pauseBtn.disabled = true;
      if (state.activeXhr) state.activeXhr.abort();
      if (state.uploadId) {
        fetch(`/api/upload/${state.uploadId}`, { method: "DELETE" }).catch(() => {});
      }
      pctEl.textContent = "Đã hủy";
      setTimeout(() => itemEl.remove(), 1000);
    });

    try {
      // Wait for network before init if currently offline
      if (!navigator.onLine) {
        barEl.classList.add("is-paused");
        pctEl.textContent = "Mất mạng — đang chờ tự nối lại...";
        await waitUntilServerReachable(state);
        if (state.cancelled) return;
        barEl.classList.remove("is-paused");
      }

      const initRes = await fetch("/api/upload/init", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          filename: file.name,
          size: file.size,
          ttl: selectedTtl,
          space: uploadSpace,
          folder: chosenFolder,
          is_public: chosenPublic,
          note: chosenNote,
          fingerprint,
        }),
      });
      const initData = await initRes.json().catch(() => ({}));
      if (!initRes.ok) {
        throw new Error(initData.detail || `Không thể khởi tạo phiên tải lên (HTTP ${initRes.status})`);
      }

      const { upload_id, chunk_size, total_chunks } = initData;
      state.uploadId = upload_id;
      const completedSet = new Set(initData.completed_parts || []);
      let baseUploadedBytes = Number(initData.received_bytes || 0);

      if (initData.resumed && baseUploadedBytes > 0) {
        const pct = Math.min(99, Math.round((baseUploadedBytes / file.size) * 100));
        barEl.style.width = `${pct}%`;
        pctEl.textContent = `Đã khôi phục từ ${pct}% — đang tải tiếp...`;
      }

      const startedAt = Date.now();
      const initialBase = baseUploadedBytes;

      for (let part = 1; part <= total_chunks; part++) {
        if (completedSet.has(part)) continue;
        if (state.cancelled) return;

        const start = (part - 1) * chunk_size;
        const end = Math.min(file.size, start + chunk_size);
        const chunkBlob = file.slice(start, end);

        while (!state.cancelled) {
          if (state.manualPaused) {
            await waitWhilePaused(state);
            if (state.cancelled) return;
          }

          if (!navigator.onLine) {
            barEl.classList.add("is-paused");
            pctEl.textContent = `Mất mạng tại mảnh ${part}/${total_chunks} — tự nối lại khi có mạng...`;
            await waitUntilServerReachable(state);
            if (state.cancelled) return;
            barEl.classList.remove("is-paused");
          }

          try {
            await sendChunkXHR(
              `/api/upload/chunk/${upload_id}?part_number=${part}`,
              chunkBlob,
              (loadedInPart) => {
                const totalSent = Math.min(file.size, baseUploadedBytes + loadedInPart);
                const pct = Math.min(99, Math.round((totalSent / file.size) * 100));
                const elapsedSec = Math.max(0.2, (Date.now() - startedAt) / 1000);
                const sessionSent = Math.max(1, totalSent - initialBase);
                const speed = sessionSent / elapsedSec;
                const eta = speed > 0 ? (file.size - totalSent) / speed : 0;
                barEl.style.width = `${pct}%`;
                pctEl.textContent = `${pct}% · ${formatBytes(totalSent)}/${formatBytes(file.size)} · ${formatBytes(speed)}/s ${formatEta(eta)}`;
              },
              state
            );
            completedSet.add(part);
            baseUploadedBytes += end - start;
            break;
          } catch (chunkErr) {
            if (state.cancelled || chunkErr.message === "CANCELLED") return;
            if (chunkErr.message === "PAUSED") {
              await waitWhilePaused(state);
              continue;
            }
            if (chunkErr.recoverable) {
              barEl.classList.add("is-paused");
              pctEl.textContent = `Mạng gián đoạn (${chunkErr.message}) — đang chờ nối lại mảnh ${part}/${total_chunks}...`;
              const backOnline = await waitUntilServerReachable(state);
              if (!backOnline || state.cancelled) return;
              // Sync already committed parts from server before resuming
              try {
                const stRes = await fetch(`/api/upload/status/${upload_id}`);
                if (stRes.ok) {
                  const st = await stRes.json();
                  (st.completed_parts || []).forEach((p) => completedSet.add(p));
                  baseUploadedBytes = Number(st.received_bytes || baseUploadedBytes);
                  if (completedSet.has(part)) {
                    barEl.classList.remove("is-paused");
                    break;
                  }
                }
              } catch (_) {}
              barEl.classList.remove("is-paused");
              continue;
            }
            throw chunkErr;
          }
        }
      }

      if (state.cancelled) return;
      pctEl.textContent = "Đang hoàn tất tệp...";
      barEl.style.width = "100%";

      // Retry complete if network drops right at finalization
      let compData = null;
      while (!state.cancelled) {
        try {
          const compRes = await fetch(`/api/upload/complete/${upload_id}`, { method: "POST" });
          compData = await compRes.json().catch(() => ({}));
          if (!compRes.ok) {
            if (compRes.status >= 500) {
              const e = new Error("Đang chờ kết nối lại để hoàn tất...");
              e.recoverable = true;
              throw e;
            }
            throw new Error(compData.detail || `Không thể hoàn tất tệp (HTTP ${compRes.status})`);
          }
          break;
        } catch (err) {
          if (err.recoverable || !navigator.onLine) {
            barEl.classList.add("is-paused");
            pctEl.textContent = "Mạng gián đoạn lúc hoàn tất — đang tự nối lại...";
            await waitUntilServerReachable(state);
            barEl.classList.remove("is-paused");
            continue;
          }
          throw err;
        }
      }

      pauseBtn.remove();
      cancelBtn.remove();
      pctEl.textContent = "Hoàn tất";
      renderResult(compData);
      showToast(`Đã lưu tệp thành công: ${compData.name}`);
      setTimeout(() => itemEl.remove(), 1400);
    } catch (err) {
      if (state.cancelled || (err && err.message === "CANCELLED")) return;
      if (state.uploadId) {
        fetch(`/api/upload/${state.uploadId}`, { method: "DELETE" }).catch(() => {});
      }
      barEl.classList.remove("is-paused");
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

  // ==========================================
  // REMOTE URL / GOOGLE DRIVE TRANSFER & AUTO-SYNC UI
  // ==========================================
  const modeTabs = document.querySelectorAll(".mode-tab");
  const remoteForm = document.getElementById("remote-transfer-form");
  const remoteUrlInput = document.getElementById("remote-url-input");
  const remoteInspectBtn = document.getElementById("btn-remote-inspect");
  const remoteStartBtn = document.getElementById("btn-remote-start");
  const remotePreviewEl = document.getElementById("remote-inspect-preview");
  const remoteJobsEl = document.getElementById("remote-jobs-list");
  const syncWatchesEl = document.getElementById("sync-watches-list");
  const refreshSyncsBtn = document.getElementById("btn-refresh-syncs");

  modeTabs.forEach((tab) => {
    tab.addEventListener("click", () => {
      const targetId = tab.dataset.tabTarget;
      modeTabs.forEach((t) => t.classList.toggle("is-active", t === tab));
      document.querySelectorAll(".tab-pane").forEach((pane) => {
        pane.hidden = pane.id !== targetId;
      });
      if (targetId === "pane-auto-sync") loadSyncWatches();
    });
  });

  async function loadSyncWatches() {
    if (!syncWatchesEl) return;
    try {
      const res = await fetch(`/api/remote/syncs?space=${encodeURIComponent(uploadSpace)}`);
      const data = await res.json().catch(() => ({}));
      const watches = data.watches || [];
      if (!watches.length) {
        syncWatchesEl.innerHTML = `<p class="empty">Chưa có thư mục Google Drive nào bật tự động đồng bộ.</p>`;
        return;
      }
      syncWatchesEl.innerHTML = watches
        .map((w) => `
          <div class="sync-watch-card" data-watch-id="${w.id}">
            <div class="sync-watch-meta">
              <strong>Thư mục lưu: ${escapeHtml(w.target_folder)} · ${w.enabled ? '<span class="active">Đang bật</span>' : '<span class="expired">Đang tạm dừng</span>'}</strong>
              <span>Nguồn Drive: <a href="${escapeHtml(w.source_url)}" target="_blank" rel="noopener">${escapeHtml(w.drive_folder_id)}</a> · Mỗi ${w.interval_minutes} phút</span>
              <span>Đã đồng bộ: <strong>${w.last_synced_count} tệp</strong> · Kiểm tra gần nhất: ${escapeHtml(w.last_checked_human)}${w.last_error ? ` · <span class="danger">Lỗi: ${escapeHtml(w.last_error)}</span>` : ""}</span>
            </div>
            <div class="sync-watch-ops">
              <button type="button" class="primary watch-run-btn" data-watch-id="${w.id}">Đồng bộ ngay</button>
              <button type="button" class="btn-outline watch-toggle-btn" data-watch-id="${w.id}">${w.enabled ? "Tạm dừng" : "Bật lại"}</button>
              <button type="button" class="danger watch-del-btn" data-watch-id="${w.id}">Xóa</button>
            </div>
          </div>`)
        .join("");
    } catch (_) {}
  }

  if (refreshSyncsBtn) {
    refreshSyncsBtn.addEventListener("click", loadSyncWatches);
  }
  if (syncWatchesEl) {
    syncWatchesEl.addEventListener("click", async (e) => {
      const runBtn = e.target.closest(".watch-run-btn");
      if (runBtn) {
        const wid = runBtn.dataset.watchId;
        runBtn.disabled = true;
        try {
          const res = await fetch(`/api/remote/syncs/${wid}/run`, { method: "POST" });
          const data = await res.json().catch(() => ({}));
          if (!res.ok) throw new Error(data.detail || "Không thể kích hoạt đồng bộ.");
          showToast("Đã kích hoạt đồng bộ thư mục Drive chạy ngầm!");
          pollRemoteJobs();
        } catch (err) {
          showToast(err.message);
        } finally {
          runBtn.disabled = false;
        }
        return;
      }
      const toggleBtn = e.target.closest(".watch-toggle-btn");
      if (toggleBtn) {
        const wid = toggleBtn.dataset.watchId;
        await fetch(`/api/remote/syncs/${wid}/toggle`, { method: "POST" }).catch(() => {});
        loadSyncWatches();
        return;
      }
      const delBtn = e.target.closest(".watch-del-btn");
      if (delBtn) {
        const wid = delBtn.dataset.watchId;
        if (!window.confirm("Xóa lịch tự động đồng bộ thư mục Drive này? (Các tệp đã lưu không bị xóa)")) return;
        await fetch(`/api/remote/syncs/${wid}`, { method: "DELETE" }).catch(() => {});
        showToast("Đã xóa lịch tự động đồng bộ.");
        loadSyncWatches();
      }
    });
  }

  if (remoteInspectBtn && remoteUrlInput && remotePreviewEl) {
    remoteInspectBtn.addEventListener("click", async () => {
      const url = remoteUrlInput.value.trim();
      if (!url) {
        showToast("Vui lòng dán đường dẫn cần dò trước.");
        return;
      }
      remoteInspectBtn.disabled = true;
      remoteInspectBtn.textContent = "Đang dò...";
      remotePreviewEl.hidden = false;
      remotePreviewEl.innerHTML = `<span class="hint">Đang kết nối phân tích đường dẫn...</span>`;
      try {
        const res = await fetch("/api/remote/inspect", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ url }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || "Không thể phân tích đường dẫn.");
        const kindLabel =
          data.kind === "gdrive_folder"
            ? "Thư mục Google Drive"
            : data.kind === "gdrive_file"
            ? "Tệp Google Drive"
            : "Liên kết tải trực tiếp";
        const listHtml = (data.files || [])
          .map((f) => `<li><bdi>${escapeHtml(f.name)}</bdi><strong>${escapeHtml(f.size_human || "")}</strong></li>`)
          .join("");
        remotePreviewEl.innerHTML = `
          <div><strong>${kindLabel}:</strong> ${escapeHtml(data.title || "")} (${data.total_files} tệp tìm thấy)</div>
          ${listHtml ? `<ul>${listHtml}</ul>` : `<p class="hint" style="margin-top:6px;">Không tìm thấy tệp công khai nào trong thư mục này.</p>`}`;
      } catch (err) {
        remotePreviewEl.innerHTML = `<span class="danger">${escapeHtml(err.message)}</span>`;
      } finally {
        remoteInspectBtn.disabled = false;
        remoteInspectBtn.textContent = "Dò tệp";
      }
    });
  }

  let remotePollTimer = null;
  let lastHeartbeatTs = 0;
  const savedLocalJobFiles = new Set();

  function renderRemoteJobs(jobs) {
    if (!remoteJobsEl) return;
    if (!jobs || !jobs.length) {
      remoteJobsEl.hidden = true;
      return;
    }
    remoteJobsEl.hidden = false;
    remoteJobsEl.innerHTML = jobs
      .map((j) => {
        const active = ["queued", "scanning", "transferring"].includes(j.status);
        const modeTag = j.background_allowed
          ? `<span class="badge-inline-ok">Chạy ngầm — tắt web vẫn tải</span>`
          : `<span class="badge-inline-warn">Giữ mở trang để tiếp tục</span>`;
        const statusLabel =
          j.status === "completed"
            ? '<span class="active">Hoàn tất 100%</span>'
            : j.status === "failed"
            ? '<span class="danger">Thất bại</span>'
            : j.status === "cancelled"
            ? '<span class="expired">Đã hủy</span>'
            : `${j.progress_pct}%${j.speed_human ? ` · ${escapeHtml(j.speed_human)}` : ""}`;
        const resultsHtml = (j.results || []).length
          ? `<div class="remote-job-results">${j.results
              .slice(-8)
              .map(
                (r) => `
                  <div class="remote-res-row">
                    <span><strong>${escapeHtml(r.name)}</strong> (${escapeHtml(r.size_human)})</span>
                    <span style="display:flex;gap:6px;">
                      <button type="button" class="primary copy-btn" style="min-height:28px;padding:0 10px;font-size:.76rem;" data-copy="${escapeHtml(r.download_url)}">Copy link</button>
                      <a href="${escapeHtml(r.share_url)}" class="btn-outline" style="min-height:28px;padding:0 10px;font-size:.76rem;">Mở xem</a>
                    </span>
                  </div>`
              )
              .join("")}</div>`
          : "";
        return `
          <div class="queue-item" data-remote-job="${escapeHtml(j.job_id)}">
            <div class="queue-head">
              <span>${escapeHtml(j.current_file || j.source_url)} (${j.completed_files}/${j.total_files || "?"} tệp)</span>
              <div class="queue-controls">
                ${active ? modeTag : ""}
                <span>${statusLabel}</span>
                ${active ? `<button type="button" class="danger cancel-remote-btn" data-job-id="${escapeHtml(j.job_id)}">Hủy</button>` : ""}
              </div>
            </div>
            <div class="progress-track"><div class="progress-bar" style="width:${j.progress_pct}%"></div></div>
            <div class="hint" style="margin-top:6px;">${escapeHtml(j.message || "")}${j.total_bytes > 0 ? ` · ${escapeHtml(j.downloaded_human)} / ${escapeHtml(j.total_human)}` : ""}</div>
            ${j.error ? `<div class="queue-error">${escapeHtml(j.error)}</div>` : ""}
            ${resultsHtml}
          </div>`;
      })
      .join("");

    // Save completed guest remote uploads into local browser history
    if (uploadSpace === "user" && localHistorySection) {
      let updatedHist = false;
      const hist = loadLocalHistory();
      jobs.forEach((j) => {
        (j.results || []).forEach((r) => {
          if (!savedLocalJobFiles.has(r.file_id) && !hist.some((x) => x.file_id === r.file_id)) {
            savedLocalJobFiles.add(r.file_id);
            hist.unshift({
              file_id: r.file_id,
              name: r.name,
              ext: (r.name.includes(".") ? r.name.split(".").pop().toUpperCase() : "TỆP").slice(0, 4),
              size_human: r.size_human,
              category: r.category,
              category_label: r.category,
              download_url: r.download_url,
              share_url: r.share_url,
            });
            updatedHist = true;
          }
        });
      });
      if (updatedHist) {
        saveLocalHistory(hist);
        renderLocalHistory();
      }
    }
  }

  async function pollRemoteJobs() {
    if (!remoteJobsEl) return;
    try {
      const res = await fetch(`/api/remote/jobs?space=${encodeURIComponent(uploadSpace)}`);
      if (!res.ok) return;
      const data = await res.json();
      const jobs = data.jobs || [];
      renderRemoteJobs(jobs);

      const activeJobs = jobs.filter((j) => ["queued", "scanning", "transferring"].includes(j.status));
      const now = Date.now();
      if (activeJobs.length > 0 && now - lastHeartbeatTs >= 4500) {
        lastHeartbeatTs = now;
        activeJobs
          .filter((j) => !j.background_allowed)
          .forEach((j) => {
            fetch(`/api/remote/jobs/${j.job_id}/heartbeat`, { method: "POST" }).catch(() => {});
          });
      }

      clearTimeout(remotePollTimer);
      if (activeJobs.length > 0) {
        remotePollTimer = setTimeout(pollRemoteJobs, 1500);
      }
    } catch (_) {}
  }

  if (remoteJobsEl) {
    remoteJobsEl.addEventListener("click", async (e) => {
      const cancelBtn = e.target.closest(".cancel-remote-btn");
      if (!cancelBtn) return;
      const jid = cancelBtn.dataset.jobId;
      cancelBtn.disabled = true;
      await fetch(`/api/remote/jobs/${jid}/cancel`, { method: "POST" }).catch(() => {});
      showToast("Đã gửi yêu cầu hủy tiến trình.");
      pollRemoteJobs();
    });
    // Auto-resume displaying any running background jobs when returning to page!
    pollRemoteJobs();
  }

  if (remoteForm && remoteUrlInput) {
    remoteForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const url = remoteUrlInput.value.trim();
      if (!url) return;

      const folderSelect = document.getElementById("upload-folder-select");
      const visSelect = document.getElementById("upload-visibility-select");
      const noteInput = document.getElementById("upload-note-input");
      const autoSyncChk = document.getElementById("remote-auto-sync-chk");
      const intervalSel = document.getElementById("remote-interval-select");

      remoteStartBtn.disabled = true;
      remoteStartBtn.textContent = "Đang khởi chạy...";
      try {
        const res = await fetch("/api/remote/start", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            url,
            space: uploadSpace,
            folder: folderSelect ? folderSelect.value : "Mặc định",
            is_public: visSelect ? visSelect.value !== "false" : true,
            note: noteInput ? noteInput.value.trim() : "",
            ttl: selectedTtl,
            auto_sync: autoSyncChk ? autoSyncChk.checked : false,
            interval_minutes: intervalSel ? parseInt(intervalSel.value, 10) : 30,
          }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || "Không thể bắt đầu đồng bộ.");
        remoteUrlInput.value = "";
        if (remotePreviewEl) remotePreviewEl.hidden = true;
        showToast(
          data.watch
            ? "Đã bắt đầu đồng bộ & bật tự động theo dõi thư mục Drive!"
            : "Đã bắt đầu chuyển tệp từ đường dẫn sang Telegram!"
        );
        pollRemoteJobs();
        if (data.watch) loadSyncWatches();
      } catch (err) {
        showToast(err.message);
      } finally {
        remoteStartBtn.disabled = false;
        remoteStartBtn.textContent = uploadSpace === "admin" ? "Đồng bộ sang Telegram" : "Chuyển sang Telegram";
      }
    });
  }
})();
