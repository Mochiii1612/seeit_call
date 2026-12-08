// Small touches on top of pages that work without it: the phone menu, the six code boxes,
// and the resend countdown. Loaded from here only (the Content-Security-Policy allows no inline script).
document.documentElement.classList.add("js");

// The sidebar on a phone: a menu button opens and closes the links.
for (const button of document.querySelectorAll(".nav-toggle")) {
  button.addEventListener("click", () => {
    const sidebar = button.closest(".sidebar");
    const open = sidebar.classList.toggle("open");
    button.setAttribute("aria-expanded", String(open));
  });
}

// The code boxes: one digit each, the cursor moves on, a pasted code fills them all.
const boxes = Array.from(document.querySelectorAll(".code-digits input"));
function fill(from, digits) {
  let i = from;
  for (const d of digits) {
    if (i >= boxes.length) break;
    boxes[i].value = d;
    boxes[i].classList.add("filled");
    i += 1;
  }
  boxes[Math.min(i, boxes.length - 1)].focus();
  if (boxes.every((b) => /^[0-9]$/.test(b.value))) boxes[0].form.requestSubmit();
}
boxes.forEach((box, i) => {
  box.addEventListener("input", () => {
    const digits = box.value.replace(/[^0-9]/g, "");
    box.value = "";
    box.classList.remove("filled");
    if (digits) fill(i, digits);
  });
  box.addEventListener("keydown", (event) => {
    if (event.key === "Backspace" && !box.value && i > 0) {
      boxes[i - 1].value = "";
      boxes[i - 1].classList.remove("filled");
      boxes[i - 1].focus();
      event.preventDefault();
    }
  });
  box.addEventListener("paste", (event) => {
    const digits = (event.clipboardData.getData("text") || "").replace(/[^0-9]/g, "");
    if (digits) {
      event.preventDefault();
      fill(i, digits);
    }
  });
});

// "Resend in 0:24": counts down, then the resend button wakes up.
const resend = document.querySelector("[data-resend-after]");
if (resend) {
  let left = Number(resend.dataset.resendAfter) || 0;
  const label = resend.querySelector(".resend-label");
  const button = resend.querySelector("button");
  const tick = () => {
    if (left <= 0) {
      button.disabled = false;
      label.textContent = "";
      return;
    }
    button.disabled = true;
    label.textContent = ` in 0:${String(left).padStart(2, "0")}`;
    left -= 1;
    setTimeout(tick, 1000);
  };
  tick();
}
