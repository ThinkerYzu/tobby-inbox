// The button stays hidden without JavaScript, because it could do nothing.
const tokenField = document.getElementById("password");
const showToken = document.getElementById("show-token");
showToken.hidden = false;
showToken.addEventListener("click", () => {
  const show = tokenField.type === "password";
  tokenField.type = show ? "text" : "password";
  showToken.setAttribute("aria-pressed", show);
});
// Password managers save a token only from a password field.
tokenField.form.addEventListener("submit", () => { tokenField.type = "password"; });
