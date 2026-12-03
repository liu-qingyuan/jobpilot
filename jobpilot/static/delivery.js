for (const form of document.querySelectorAll("[data-delivery-form]")) {
  const button = form.querySelector('button[type="submit"]');
  const progress = form.querySelector("[data-delivery-progress]");

  form.addEventListener("submit", (event) => {
    if (button.disabled) {
      event.preventDefault();
      return;
    }
    button.disabled = true;
    progress.textContent = progress.dataset.deliveryProgress;
  });

  window.addEventListener("pageshow", () => {
    button.disabled = false;
    progress.textContent = "";
  });
}
