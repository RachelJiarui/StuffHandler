(function () {
  "use strict";

  // Add-a-want page: PhotoPicker handles file picking/previews; this wires
  // it up and bundles the picked photos with the label fields edit.js
  // already wired (name/tags/notes) into one multipart request — no
  // processing queue, so this is a single step.

  document.addEventListener("DOMContentLoaded", function () {
    var form = document.querySelector(".edit-form");
    var drop = document.getElementById("file-drop");
    if (!form || !drop) return; // not the add-a-want page

    var btn = form.querySelector(".btn-primary");
    var errsEl = document.getElementById("want-errors");

    var picker = window.PhotoPicker.init({
      drop: drop,
      input: document.getElementById("file-input"),
      previews: document.getElementById("file-previews"),
      cameraBtn: document.getElementById("camera-btn"),
      cameraInput: document.getElementById("camera-input"),
    });

    // Registered after edit.js's own submit listener (script order in
    // wants_new.html), so its notes.syncToRaw() has already run by the
    // time this fires and reads the form.
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      var files = picker.getFiles();
      if (!files.length) {
        errsEl.textContent = "Add at least one photo.";
        errsEl.hidden = false;
        return;
      }
      errsEl.hidden = true;
      btn.disabled = true;
      btn.textContent = "Saving…";

      var body = new FormData(form);
      files.forEach(function (f) { body.append("photos", f, f.name); });

      fetch(form.action, {
        method: "POST",
        body: body,
        headers: { "X-Requested-With": "fetch" },
      })
        .then(function (r) {
          return r.json().then(function (data) { return { ok: r.ok, data: data }; });
        })
        .then(function (result) {
          if (!result.ok) {
            errsEl.textContent = result.data.error || "Couldn't save — try again.";
            errsEl.hidden = false;
            btn.disabled = false;
            btn.textContent = "Save want";
            return;
          }
          window.location.href = result.data.redirect;
        })
        .catch(function () {
          errsEl.textContent = "Couldn't save — check the server and try again.";
          errsEl.hidden = false;
          btn.disabled = false;
          btn.textContent = "Save want";
        });
    });
  });
})();
