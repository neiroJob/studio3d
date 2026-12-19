// В последней строке списка меню может не помещаться под кнопкой.
document.addEventListener("toggle", event => {
  const details = event.target;
  if (!details.matches?.(".printer-file-list details.menu-wrap[open]")) return;
  const menu = details.querySelector(".menu");
  if (menu.getBoundingClientRect().bottom > window.innerHeight - 8) {
    const top = details.querySelector("summary").getBoundingClientRect().top;
    menu.style.top = Math.max(8, top - menu.offsetHeight - 4) + "px";
  }
}, true);

// Данные о моделях и разрешённых командах приходят из тех же профилей, что и на сервере.
(() => {
  const form = document.getElementById("printer-form");
  if (!form) return;
  const groups = JSON.parse(document.getElementById("profiles-data").textContent);
  const make = form.querySelector("#f-man");
  const model = form.elements.profile_id;
  const level = form.elements.access_level;
  const port = form.elements.port;
  const power = form.elements.power_w;
  const hours = form.elements.print_hours_base;
  const hoursHelp = hours.closest(".field").querySelector(".helptext");
  const defaultHoursHelp = hoursHelp.textContent;
  const key = form.elements.api_key;
  const keyField = key.closest(".field");
  const keyHelp = keyField.querySelector(".helptext");
  const defaultKeyHelp = keyHelp.textContent;
  const profileBox = form.querySelector(".printer-profile");
  const manualLink = form.querySelector(".printer-manual-link");
  const checkButton = form.querySelector("[hx-post]");
  const result = form.querySelector("#check-result");
  // Поле адреса обязательно только у сетевых профилей, у ручного вся строка скрыта.
  form.querySelector("label[for=id_host]").append(form.querySelector(".required-mark").cloneNode(true));
  const profiles = new Map();
  for (const [manufacturer, models] of Object.entries(groups)) {
    make.add(new Option(manufacturer, manufacturer));
    for (const p of models) profiles.set(p.id, { ...p, manufacturer });
  }

  const protocols = { moonraker: "Klipper / Moonraker", creality_native: "Creality WebSocket", bambu: "Bambu Lab MQTT/TLS" };
  const cameras = { mjpeg_snapshot: "Снимки MJPEG", webrtc_iframe: "Страница WebRTC в карточке", bambu_tls: "Снимки по TLS", none: "Нет в профиле" };
  const commands = {
    start_file: "запуск печати", pause: "пауза", resume: "продолжение", cancel: "отмена",
    light: "свет", upload: "загрузка", rename_file: "переименование", delete_file: "удаление файлов",
    heaters_off: "выключение нагрева"
  };
  // Версии из описаний проверенных конфигураций в YAML. Это подсказки, не определение прошивки.
  const compatibility = {
    bambu_a1: "Проверяли с прошивкой 01.09.00.00. Включите «Только локальная сеть» и «Режим разработчика». Файлы передаются по FTPS.",
    creality_k1: "Для штатной прошивки с протоколом Creality. Проверяли на версии 1.3.5.22.",
    creality_k1c: "Для K1C 2025 с Moonraker. Проверяли на сборке nexusp v0.1.1.",
    elegoo_neptune_4_max: "Требуется прошивка OpenNept4une. Кнопка света управляет подсветкой рамы."
  };
  const initial = profiles.get(model.value);
  let autoPort = initial && port.value === String(initial.port);
  if (initial?.driver === "manual") port.value = "";
  let autoPower = initial && power.value === String(initial.power_w);
  let autoHours = false;
  let pendingCheck;

  function showCommands() {
    const p = profiles.get(model.value);
    if (!p || p.driver === "manual") return;
    const allowed = p.commands_by_level[level.value] || [];
    const labels = Object.keys(commands).filter(id => allowed.includes(id)).map(id => commands[id]);
    profileBox.querySelector("[data-commands]").textContent = labels.join(", ") || "Нет команд управления";
  }

  function showProfile() {
    const p = profiles.get(model.value);
    const manual = p?.driver === "manual";
    for (const field of [form.elements.host, port, key, form.elements.enabled, level]) {
      if (!field) continue;
      field.closest(".field").hidden = manual;
      field.disabled = manual;
    }
    for (const el of form.querySelectorAll("[data-connection]")) el.hidden = manual;
    form.elements.host.required = !manual;
    checkButton.disabled = manual;
    form.querySelector("[data-manual-note]").hidden = !manual;
    manualLink.hidden = manual || !profiles.has("manual");
    hoursHelp.textContent = manual ? "Укажите уже накопленную наработку." : defaultHoursHelp;
    port.placeholder = p && !manual ? String(p.port) : "";
    if (!power.value || autoPower) {
      power.value = p?.power_w ?? "";
      autoPower = !!power.value;
    }
    if (autoPort && p !== initial) port.value = "";
    const bambu = p?.driver === "bambu";
    keyField.querySelector("label").textContent = bambu ? "Код доступа" : "API-ключ";
    keyHelp.textContent = bambu ? "Код с экрана принтера в разделе «Настройки → Сеть»."
      : p?.driver === "creality_native" ? "Для этого профиля ключ не нужен." : defaultKeyHelp;
    profileBox.hidden = !p || manual;
    if (profileBox.hidden) return;
    profileBox.querySelector("[data-protocol]").textContent = (protocols[p.driver] || p.driver) + " · порт по умолчанию " + p.port;
    profileBox.querySelector("[data-verification]").textContent = p.verified ? "Профиль проверен на принтере" : "Профиль требует проверки";
    profileBox.querySelector("[data-camera]").textContent = cameras[p.camera_type] || p.camera_type;
    profileBox.querySelector("[data-compatibility]").textContent = (compatibility[p.id] || "") +
      (p.light_native_port ? " Свет работает через отдельный порт " + p.light_native_port + "." : "");
    showCommands();
  }

  function fillModels(selected = "") {
    model.replaceChildren(new Option(make.value ? "Выберите" : "Сначала производитель", ""));
    for (const p of groups[make.value] || []) {
      const suffix = p.verified || p.driver === "manual" ? "" : " (не проверено)";
      model.add(new Option(p.model + suffix, p.id));
    }
    model.disabled = !make.value;
    model.value = selected;
    showProfile();
  }

  // Результат и часы относятся только к тому адресу и профилю, для которых запросили проверку.
  function invalidateCheck() {
    pendingCheck?.abort();
    result.replaceChildren();
    if (autoHours) hours.value = "";
    autoHours = false;
  }
  checkButton.addEventListener("htmx:beforeRequest", event => {
    invalidateCheck();
    pendingCheck = event.detail.xhr;
  });
  checkButton.addEventListener("htmx:afterRequest", event => {
    if (pendingCheck !== event.detail.xhr) return;
    pendingCheck = null;
    if (event.detail.failed) result.textContent = "Не удалось выполнить проверку. Повторите попытку.";
  });
  result.addEventListener("htmx:afterSwap", () => {
    const box = result.querySelector("[data-fill-hours]");
    if (!box) return;
    autoHours = !hours.value;
    if (autoHours) hours.value = box.dataset.fillHours.replace(",", ".");
    box.querySelector("[data-hours-note]").textContent = autoHours
      ? " — подставлено в поле ниже" : " — оставлено ваше значение";
  });
  port.addEventListener("input", () => { autoPort = false; });
  power.addEventListener("input", () => { autoPower = false; });
  hours.addEventListener("input", () => { autoHours = false; });
  for (const field of [form.elements.host, port, key]) field.addEventListener("input", invalidateCheck);
  level.addEventListener("change", showCommands);
  make.addEventListener("change", () => { invalidateCheck(); fillModels(); });
  model.addEventListener("change", () => { invalidateCheck(); showProfile(); });
  const manual = [...profiles.values()].find(p => p.driver === "manual");
  if (manual) {
    manualLink.addEventListener("click", () => {
      invalidateCheck();
      make.value = manual.manufacturer;
      fillModels(manual.id);
      form.elements.name.focus();
    });
  }
  make.value = initial?.manufacturer || (Object.keys(groups).length === 1 ? Object.keys(groups)[0] : "");
  fillModels(initial?.id);
})();
