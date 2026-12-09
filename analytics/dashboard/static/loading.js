// Индикатор загрузки: полоса вверху страницы и «Загрузка…» на нажатой кнопке — при отправке формы, смене месяца
// и переходе по меню, вкладкам и ссылкам дашборда. Повторное нажатие не отправляет запрос второй раз.
(function () {
  const body = document.body;

  function start() {
    body.classList.add("is-loading");
  }

  // подпись кнопки: у кнопок с иконкой — отдельный span, чтобы «Загрузка…» не стирала иконку
  function labelOf(el) {
    return el.querySelector(".action-label") || el;
  }

  function reset() {
    body.classList.remove("is-loading");
    document.querySelectorAll("form[data-sending]").forEach((form) => {
      delete form.dataset.sending;
      form.querySelectorAll("button, select, input").forEach((x) => { x.disabled = false; });
    });
    document.querySelectorAll(".is-busy").forEach((btn) => {
      btn.classList.remove("is-busy");
      if (btn.dataset.label) labelOf(btn).textContent = btn.dataset.label;
    });
  }

  document.addEventListener("submit", (e) => {
    const form = e.target;
    if (form.dataset.sending) { e.preventDefault(); return; }
    form.dataset.sending = "1";
    const btn = e.submitter && e.submitter.tagName === "BUTTON" ? e.submitter : form.querySelector("button[type=submit]");
    if (btn) {
      btn.dataset.label = labelOf(btn).textContent;
      labelOf(btn).textContent = btn.dataset.busy || "Загрузка…";
      btn.classList.add("is-busy");
    }
    // поля выключаются после отправки — иначе нажатая кнопка не передаст своё значение
    setTimeout(() => form.querySelectorAll("button, select, input").forEach((x) => { x.disabled = true; }), 0);
    start();
  });

  // смена месяца отправляет форму сама
  document.addEventListener("change", (e) => {
    const el = e.target;
    if (el.matches("select[data-autosubmit]") && el.form) {
      if (el.form.requestSubmit) el.form.requestSubmit(); else { start(); el.form.submit(); }
    }
  });

  document.addEventListener("click", (e) => {
    const a = e.target.closest("a[href]");
    if (!a || e.defaultPrevented || e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
    if (a.dataset.busy) {  // файл собирается на сервере несколько секунд: показать это на кнопке, страница остаётся
      if (a.classList.contains("is-busy")) { e.preventDefault(); return; }
      a.dataset.label = labelOf(a).textContent;
      labelOf(a).textContent = a.dataset.busy;
      a.classList.add("is-busy");
      setTimeout(reset, 12000);
      return;
    }
    if (a.target || a.hasAttribute("download")) return;
    const url = new URL(a.href, location.href);
    if (url.origin !== location.origin || url.pathname.endsWith(".csv")) return;
    if (url.pathname === location.pathname && url.search === location.search) return;  // якорь на той же странице
    start();
  });

  // «назад» в браузере возвращает страницу из кэша — снять индикатор
  window.addEventListener("pageshow", (e) => { if (e.persisted) reset(); });
})();
