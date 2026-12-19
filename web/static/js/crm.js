// Сервер отдельно проверяет принадлежность контакта клиенту и права на каждую операцию.
(() => {
  const form = document.querySelector("[data-order-form]");
  if (form) {
    const client = form.elements.client;
    const contact = form.elements.contact;
    const options = Array.from(contact.options);
    function updateContacts() {
      const selected = contact.value;
      const choices = options.filter(option => !option.value || option.dataset.client === client.value);
      contact.replaceChildren(...choices);
      contact.value = choices.some(option => option.value === selected) ? selected : "";
      contact.disabled = !client.value;
    }
    client.addEventListener("change", updateContacts);
    updateContacts();
  }

  document.addEventListener("submit", event => {
    const message = event.target.dataset.confirm;
    if (message && !window.confirm(message)) event.preventDefault();
  });
})();
