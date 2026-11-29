const disclosure = document.getElementById("advanced");
const detailsLink = document.getElementById("advanced-link");

detailsLink.addEventListener("click", () => {
  disclosure.open = true;
});

if (location.hash === detailsLink.hash) {
  disclosure.open = true;
}
