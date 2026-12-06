// The review page's script. Everything it does adds to a page that works without it.

// The long-text note follows the textarea as you type. Without JS it shows
// how the text was when the page loaded.
document.querySelectorAll("textarea[data-long-chars]").forEach(function (area) {
  var note = area.form && area.form.querySelector("[data-long-note]");
  if (!note) return;
  var limit = parseInt(area.getAttribute("data-long-chars"), 10);
  var update = function () { note.hidden = Array.from(area.value).length <= limit; };
  area.addEventListener("input", update);
  area.reviewLong = update;
  update();
});

// The control of that name the form will send: with Send to, the identity
// block of a server not chosen is disabled.
function sent(form, name) {
  return Array.from(form.elements).filter(function (field) {
    return field.name === name && !field.matches(":disabled");
  })[0] || null;
}

// "Today, 09:15", "Yesterday, 17:42", "3 Dec, 17:42" or "3 Dec 2025, 17:42", as
// readable_time writes it. The value as it is when it isn't an ISO 8601 time: Date reads
// "1" or "Dec 3 2026" too, and Python doesn't.
var MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
var ISO = /^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?$/;
function midnight(date) {
  // setHours, not new Date(y, m, d): that one reads a year below 100 as 19xx.
  var day = new Date(date.getTime());
  day.setHours(0, 0, 0, 0);
  return day;
}
function readable(value) {
  if (!ISO.test(value)) return value;
  // Date reads only the extended form: a T, and an offset with its colon.
  var when = new Date(/^\d{4}-\d{2}-\d{2}$/.test(value) ? value + "T00:00" : value.replace(" ", "T").replace(/([+-]\d{2})(\d{2})$/, "$1:$2"));
  if (isNaN(when.getTime())) return value;
  var pad = function (n) { return (n < 10 ? "0" : "") + n; };
  var day = midnight(when);
  var today = midnight(new Date());
  var days = Math.round((today - day) / 86400000);
  var prefix;
  if (days === 0) prefix = "Today";
  else if (days === 1) prefix = "Yesterday";
  else if (day.getFullYear() === today.getFullYear()) prefix = day.getDate() + " " + MONTHS[day.getMonth()];
  else prefix = day.getDate() + " " + MONTHS[day.getMonth()] + " " + day.getFullYear();
  return prefix + ", " + pad(when.getHours()) + ":" + pad(when.getMinutes());
}

// Filed under: a value as its summary shows it. With auth off a blank org, team or person
// is filled from the identity file, as Approve does; a token's reads as its placeholder
// ("your token's"); any other blank is not set.
function shown(field, name) {
  if (!field) return "";
  var value = field.value.trim();
  if (name === "occurred_at") return readable(value);
  if (!value && field.getAttribute("data-fallback")) return field.getAttribute("data-fallback");
  if (!value && name !== "remote_repo" && field.placeholder) return field.placeholder;
  return value;
}

function needsLook(form) {
  return ["org", "team", "person", "remote_repo"].some(function (name) {
    return !shown(sent(form, name), name);
  });
}

// Each Approve form: the note's label and "Files as" follow Kind, and Filed
// under's summary follows its inputs and the Send to choice.
document.querySelectorAll("form[id^='approve-']").forEach(function (form) {
  var label = form.querySelector("label[data-note-label]");
  var filesAs = form.querySelector("[data-files-as]");
  var sessionId = form.elements.namedItem("session_id");
  var refresh = function () {
    var kind = form.querySelector("input[name=kind]:checked");
    if (label && kind) label.textContent = kind.getAttribute("data-note");
    if (filesAs && kind && sessionId) {
      var person = sent(form, "person");
      var who = (person && (person.value.trim() || person.getAttribute("data-fallback"))) || "‹person›";
      filesAs.textContent = who + "-" + kind.value + "-" + sessionId.value;
    }
    form.querySelectorAll("[data-kv]").forEach(function (cell) {
      var text = shown(sent(form, cell.getAttribute("data-kv")), cell.getAttribute("data-kv"));
      cell.textContent = text;
      if (!text) {
        var missing = document.createElement("span");
        missing.className = "missing";
        missing.textContent = "Not set";
        cell.appendChild(missing);
      }
    });
  };
  form.addEventListener("input", refresh);
  form.addEventListener("change", refresh);
  form.reviewRefresh = refresh;
});

// Send to: the identity block of the chosen server is the one sent. Without JS
// the choice stays off, and the hidden home field is sent. A change stores a
// commit, so it goes home: the other servers are offered for the other kinds.
document.querySelectorAll("select[data-send-to]").forEach(function (choice) {
  var form = choice.form;
  var blocks = form.querySelectorAll("fieldset[data-identity]");
  var home = form.querySelector("input[data-home]");
  var filed = form.querySelector("details.filed");
  var show = function () {
    var kind = form.querySelector("input[name=kind]:checked");
    var change = kind && kind.value === "change";
    Array.from(choice.options).forEach(function (option, index) {
      option.disabled = change && index > 0;
    });
    if (change) choice.selectedIndex = 0;
    blocks.forEach(function (block) {
      var on = block.getAttribute("data-identity") === choice.value;
      block.disabled = !on;
      block.hidden = !on;
    });
    if (form.reviewRefresh) form.reviewRefresh();
  };
  if (home) home.disabled = true;
  choice.disabled = false;
  choice.addEventListener("change", function () {
    show();
    // The chosen server's values need a look: open Filed under on them.
    if (filed && needsLook(form)) filed.open = true;
  });
  form.addEventListener("change", function (event) {
    if (event.target.name === "kind") show();
  });
  form.reviewShow = show;
  show();
});

// Enter on a Kind/Domain segment or bulk-reject checkbox never submits. In a text field Enter clicks
// the form's first submit button, the disabled one, so nothing happens. For a radio Chrome passes over
// a disabled button to Approve, and on an index checkbox Enter could accidentally submit #bulk-reject.
document.addEventListener("keydown", function (event) {
  var target = event.target;
  if (
    event.key === "Enter" &&
    (target.type === "radio" || target.type === "checkbox") &&
    target.form &&
    (target.form.id.indexOf("approve-") === 0 || target.form.hasAttribute("data-bulk-form"))
  ) {
    event.preventDefault();
  }
});

// Submitting shows it: a spinner on the button pressed, and both buttons off,
// so a double click can't approve twice.
document.querySelectorAll("article.bundle").forEach(function (bundle) {
  var buttons = bundle.querySelectorAll("footer button[form]");
  bundle.querySelectorAll("form").forEach(function (form) {
    form.addEventListener("submit", function (event) {
      if (bundle.hasAttribute("data-sending")) {
        event.preventDefault();
        return;
      }
      bundle.setAttribute("data-sending", "");
      var pressed = event.submitter || bundle.querySelector("footer button[form='" + form.id + "']");
      if (pressed) pressed.setAttribute("aria-busy", "true");
      buttons.forEach(function (button) { button.disabled = true; });
    });
  });
});

// Back to the page. From the browser's cache, the buttons work again. Without the cache the
// browser puts back what was typed and chosen after this script ran, and Firefox keeps a
// button disabled across a reload: what follows the fields is worked out again.
window.addEventListener("pageshow", function () {
  document.querySelectorAll("article.bundle").forEach(function (bundle) {
    bundle.removeAttribute("data-sending");
    bundle.querySelectorAll("footer button[form]").forEach(function (button) {
      button.disabled = false;
      button.removeAttribute("aria-busy");
    });
  });
  document.querySelectorAll("form[data-confirm]").forEach(function (form) {
    form.removeAttribute("data-sending");
    form.querySelectorAll("button[type=submit]").forEach(function (button) {
      button.disabled = false;
      button.removeAttribute("aria-busy");
    });
    if (form.reviewBulkSync) form.reviewBulkSync();
  });
  document.querySelectorAll("textarea[data-long-chars]").forEach(function (area) {
    if (area.reviewLong) area.reviewLong();
  });
  document.querySelectorAll("form[id^='approve-']").forEach(function (form) {
    if (form.reviewShow) form.reviewShow();
    else if (form.reviewRefresh) form.reviewRefresh();
  });
});

// Safe bulk-Reject: checkbox selection helpers and confirmation prompts.
// Works without JS (plain HTML form POST); never touches Approve.
document.querySelectorAll("form[data-bulk-form]").forEach(function (form) {
  var helpers = form.querySelector("[data-select-helpers]");
  var countEl = form.querySelector("[data-selected-count]");
  var submitBtn = form.querySelector("[data-bulk-submit]");
  var boxes = Array.from(form.querySelectorAll("input[type=checkbox][name=bundle]"));
  if (helpers) helpers.hidden = false;
  var sync = function () {
    var checked = boxes.filter(function (box) { return box.checked; }).length;
    if (countEl) countEl.textContent = checked + " selected";
    if (submitBtn) submitBtn.disabled = checked === 0;
  };
  var allBtn = form.querySelector("[data-select-all]");
  var noneBtn = form.querySelector("[data-select-none]");
  if (allBtn) {
    allBtn.addEventListener("click", function () {
      boxes.forEach(function (box) { box.checked = true; });
      sync();
    });
  }
  if (noneBtn) {
    noneBtn.addEventListener("click", function () {
      boxes.forEach(function (box) { box.checked = false; });
      sync();
    });
  }
  boxes.forEach(function (box) { box.addEventListener("change", sync); });
  form.reviewBulkSync = sync;
  sync();
});

document.querySelectorAll("form[data-confirm]").forEach(function (form) {
  form.addEventListener("submit", function (event) {
    if (form.hasAttribute("data-sending")) {
      event.preventDefault();
      return;
    }
    var message = form.getAttribute("data-confirm") || "Reject these bundles?";
    if (form.hasAttribute("data-bulk-form")) {
      var checked = form.querySelectorAll("input[type=checkbox][name=bundle]:checked").length;
      if (checked === 0) {
        event.preventDefault();
        return;
      }
      message = "Reject " + checked + (checked === 1 ? " selected bundle?" : " selected bundles?");
    }
    if (!window.confirm(message)) {
      event.preventDefault();
      return;
    }
    form.setAttribute("data-sending", "");
    var pressed = event.submitter || form.querySelector("button[type=submit]");
    if (pressed) pressed.setAttribute("aria-busy", "true");
    form.querySelectorAll("button[type=submit]").forEach(function (button) { button.disabled = true; });
  });
});

// Session draft helpers: keep session textareas blank by default so Approve stays deliberate,
// while letting a person pull in the selected commit message or last agent message to edit.
document.querySelectorAll("article.bundle").forEach(function (bundle) {
  var bar = bundle.querySelector("[data-draft-helpers]");
  var area = bundle.querySelector("textarea[name=text]");
  if (!bar || !area) return;
  bar.hidden = false;
  var fill = function (text) {
    var cleaned = (text || "").trim();
    if (!cleaned) return;
    if (area.value.trim() && area.value.trim() !== cleaned && !window.confirm("Replace the current note text?")) {
      return;
    }
    area.value = cleaned;
    area.focus();
    if (area.reviewLong) area.reviewLong();
  };
  var commitBtn = bar.querySelector("[data-fill-commit]");
  if (commitBtn) {
    commitBtn.addEventListener("click", function () {
      var picked = bundle.querySelector("input[name=commit]:checked");
      if (picked) fill(picked.getAttribute("data-commit-text") || "");
    });
  }
  var msgBtn = bar.querySelector("[data-fill-message]");
  if (msgBtn) {
    msgBtn.addEventListener("click", function () {
      var said = bundle.querySelector("blockquote.said");
      if (said) fill(said.textContent || "");
    });
  }
});

// A long queue: j and k move to the next and the previous bundle, and focus it. No key approves or
// rejects. They do nothing while focus is in a field or anything editable, or with a modifier held,
// so a "j" typed in the note never jumps away.
(function () {
  var bundles = Array.from(document.querySelectorAll("article.bundle"));
  var keys = document.querySelector("[data-keys]");
  if (keys) keys.hidden = bundles.length < 2;
  if (bundles.length < 2) return;
  var still = window.matchMedia("(prefers-reduced-motion: reduce)");
  bundles.forEach(function (bundle) { bundle.tabIndex = -1; });

  // The line a bundle's top sits on after a jump: its scroll margin, under the sticky bar.
  function line(bundle) {
    return parseFloat(getComputedStyle(bundle).scrollMarginTop) || 0;
  }

  // The bundle at the top of the window: the last one whose top is at or above that line.
  function current() {
    var at = -1;
    bundles.forEach(function (bundle, index) {
      if (bundle.getBoundingClientRect().top <= line(bundle) + 2) at = index;
    });
    return at;
  }

  // Where the last j or k is going. Until its scroll ends, the next press counts from there: the
  // window is still on its way, so current() would send a quick second j to the same bundle.
  var going = -1;
  var settled = 0;
  function arrived() {
    going = -1;
    clearTimeout(settled);
  }
  window.addEventListener("scrollend", arrived);

  function go(index) {
    var bundle = bundles[index];
    if (!bundle) return;
    going = index;
    clearTimeout(settled);
    // Safari has no scrollend: a smooth scroll is over well within a second.
    settled = setTimeout(arrived, 1000);
    bundle.focus({ preventScroll: true });
    bundle.scrollIntoView({ behavior: still.matches ? "auto" : "smooth", block: "start" });
  }

  document.addEventListener("keydown", function (event) {
    if (event.key !== "j" && event.key !== "k") return;
    if (event.defaultPrevented || event.isComposing || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    var target = event.target;
    if (target.isContentEditable || (target.closest && target.closest("input, textarea, select, [contenteditable]"))) return;
    event.preventDefault();
    if (going >= 0) {
      go(event.key === "j" ? going + 1 : going - 1);
      return;
    }
    var at = current();
    if (event.key === "j") {
      go(at + 1);
    } else if (at >= 0 && bundles[at].getBoundingClientRect().top < line(bundles[at]) - 2) {
      // Partway down a bundle: k goes back to its top first.
      go(at);
    } else {
      go(at - 1);
    }
  });
})();
