/**
 * Copyright 2025 Aman
 * Licensed under the Apache License, Version 2.0
 */

(function () {
  const key = "teledrive-theme";
  const btn = document.getElementById("theme-toggle");

  if (!btn) return;

  let theme = window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  try {
    theme = localStorage.getItem(key) || theme;
  } catch {
    // Storage can be blocked in private browsing.
  }

  function showTheme() {
    document.documentElement.dataset.theme = theme;
    btn.textContent = theme === "dark" ? "Chế độ sáng" : "Chế độ tối";
    btn.hidden = false;
  }
  showTheme();
  btn.onclick = () => {
    theme = theme === "dark" ? "light" : "dark";
    showTheme();
    try {
      localStorage.setItem(key, theme);
    } catch {
      // The selection still applies to this page.
    }
  };

  const status = document.querySelector("footer");
  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (form.dataset.confirm && !window.confirm(form.dataset.confirm)) {
      event.preventDefault();
      return;
    }
    if (status) {
      status.textContent = form.method === "get" ? "Đang tìm kiếm..." : "Đang xử lý...";
    }
    const submitBtn = form.querySelector("button");
    if (submitBtn) submitBtn.disabled = true;
  });
  window.addEventListener("pageshow", () => {
    if (status) status.textContent = "";
    document.querySelectorAll("form button:disabled").forEach((button) => {
      button.disabled = false;
    });
  });
})();
