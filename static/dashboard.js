document.addEventListener("click", (event) => {
  const link = event.target.closest("[data-refresh]");
  if (!link) return;

  link.textContent = "Refreshing…";
  link.setAttribute("aria-busy", "true");
});
