(() => {
  for (const form of document.querySelectorAll("form[data-stock-confirm]")) {
    form.addEventListener("submit", (event) => {
      if (!window.confirm(form.dataset.stockConfirm)) event.preventDefault();
    });
  }

  const form = document.querySelector("form[data-stock-movement]");
  if (!form) return;

  const item = form.elements.namedItem("item");
  const spool = form.elements.namedItem("spool");
  const empty = spool.options[0];
  const options = Array.from(spool.options).slice(1);
  function updateSpools() {
    const current = spool.value;
    const matches = options.filter((option) => option.dataset.item === item.value);
    empty.textContent = !item.value ? "Сначала выберите позицию" :
      matches.length ? "Выберите катушку" : "Без катушки";
    spool.replaceChildren(empty, ...matches);
    spool.value = matches.some((option) => option.value === current) ? current : "";
    spool.disabled = matches.length === 0;
    spool.required = matches.length > 0;
  }
  item.addEventListener("change", updateSpools);
  // Не отключаем кнопку черновика: её name и value должны уйти с формой.
  form.addEventListener("submit", (event) => {
    if (form.getAttribute("aria-busy") === "true") event.preventDefault();
    if (!event.defaultPrevented) form.setAttribute("aria-busy", "true");
  });
  window.addEventListener("pageshow", () => {
    form.removeAttribute("aria-busy");
    updateSpools();
  });
  updateSpools();
})();
