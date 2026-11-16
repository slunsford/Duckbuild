// Passkey registration and sign-in for forms marked data-passkey="register" or "login".
//
// The form posts its fields to data-options-url, hands the options to the
// browser's WebAuthn API, then posts the credential to data-finish-url, which
// answers with {redirect} or {error}.

const supported =
  window.PublicKeyCredential &&
  typeof PublicKeyCredential.parseCreationOptionsFromJSON === "function" &&
  typeof PublicKeyCredential.parseRequestOptionsFromJSON === "function";

async function postJSON(url, init) {
  const response = await fetch(url, { method: "POST", credentials: "same-origin", ...init });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.error || "Something went wrong. Please try again.");
  return body;
}

async function runCeremony(form) {
  const kind = form.dataset.passkey;
  const options = await postJSON(form.dataset.optionsUrl, { body: new FormData(form) });

  let credential;
  try {
    credential =
      kind === "register"
        ? await navigator.credentials.create({
            publicKey: PublicKeyCredential.parseCreationOptionsFromJSON(options),
          })
        : await navigator.credentials.get({
            publicKey: PublicKeyCredential.parseRequestOptionsFromJSON(options),
          });
  } catch (error) {
    if (error.name === "NotAllowedError") throw new Error("The passkey request was cancelled or timed out.");
    if (error.name === "InvalidStateError") throw new Error("This device already has a passkey for this account.");
    throw error;
  }

  const result = await postJSON(form.dataset.finishUrl, {
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(credential.toJSON()),
  });
  window.location.assign(result.redirect || "/");
}

function bind(form) {
  const error = form.querySelector(".form-error");
  const button = form.querySelector("button");
  const showError = (message) => {
    error.textContent = message;
    error.hidden = false;
  };

  if (!supported) {
    showError("This browser doesn't support passkeys. Use a current version of Safari, Chrome, Edge or Firefox.");
    button.disabled = true;
    return;
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!form.reportValidity()) return;
    error.hidden = true;
    button.disabled = true;
    try {
      await runCeremony(form);
    } catch (e) {
      showError(e.message);
      button.disabled = false;
    }
  });
}

document.querySelectorAll("form[data-passkey]").forEach(bind);
