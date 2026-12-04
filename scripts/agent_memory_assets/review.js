// The review page's script. Everything it does adds to a page that works without it.

// The long-text note follows the textarea as you type. Without JS it shows
// how the text was when the page loaded.
document.querySelectorAll("textarea[data-long-chars]").forEach(function (area) {
  var note = area.form && area.form.querySelector("[data-long-note]");
  if (!note) return;
  var limit = parseInt(area.getAttribute("data-long-chars"), 10);
  var update = function () { note.hidden = Array.from(area.value).length <= limit; };
  area.addEventListener("input", update);
  update();
});

// Send to: the identity block of the chosen server is the one sent. Without JS
// the choice stays off, and the hidden home field is sent. A change stores a
// commit, so it goes home: the other servers are offered for the other kinds.
document.querySelectorAll("select[data-send-to]").forEach(function (choice) {
  var form = choice.form;
  var blocks = form.querySelectorAll("fieldset[data-identity]");
  var home = form.querySelector("input[data-home]");
  var kind = form.querySelector("select[name=kind]");
  var show = function () {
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
  };
  if (home) home.disabled = true;
  choice.disabled = false;
  choice.addEventListener("change", show);
  if (kind) kind.addEventListener("change", show);
  show();
});
