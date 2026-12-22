(function () {
  "use strict";

  // Want detail page: add more photos, select photos and run them through
  // the same background-removal/AI clean-up pipeline as Add Items, pin a
  // cover photo, and revert/dismiss. Polls while any photo is processing
  // (same server-rendered-HTML-swap pattern as queue.js). The toolbar is
  // static markup (unlike the closet Queue's, which lives inside the swap
  // target) — only the photo grid itself gets replaced on every update.

  document.addEventListener("DOMContentLoaded", function () {
    var photosEl = document.getElementById("want-photos");
    if (!photosEl) return; // not the want detail page

    var wantId = photosEl.dataset.wantId;
    var base = "/wants/" + wantId;
    var pollTimer = null;

    function apiUrl(path) { return base + path; }

    // ---- rendering / polling ----------------------------------------------

    function applyPhotos(data) {
      photosEl.innerHTML = data.photos_html;
      syncToolbar();
      schedulePoll(data.processing > 0);
    }

    function refreshPhotos() {
      fetch(apiUrl("/photos/status"), { headers: { "X-Requested-With": "fetch" } })
        .then(function (r) { return r.json(); })
        .then(applyPhotos)
        .catch(function () { schedulePoll(true); }); // transient — retry
    }

    function schedulePoll(active) {
      clearTimeout(pollTimer);
      if (active) pollTimer = setTimeout(refreshPhotos, 2500);
    }

    if (parseInt(photosEl.dataset.processing, 10) > 0) schedulePoll(true);

    document.addEventListener("visibilitychange", function () {
      if (!document.hidden) refreshPhotos();
    });

    // ---- selection + toolbar -----------------------------------------------

    var toolbar = document.getElementById("photo-toolbar");
    var countEl = document.getElementById("photo-selected-count");
    var runBtn = document.getElementById("process-run");
    var clearBtn = document.getElementById("photo-clear-selection");

    function selectedIds() {
      return Array.prototype.map.call(
        photosEl.querySelectorAll(".ucard-check:checked"),
        function (c) { return c.closest(".ucard").dataset.id; }
      );
    }

    function syncToolbar() {
      var n = selectedIds().length;
      toolbar.hidden = n === 0;
      countEl.textContent = n + " selected";
    }
    syncToolbar();

    photosEl.addEventListener("change", function (e) {
      if (e.target.classList.contains("ucard-check")) syncToolbar();
    });

    clearBtn.addEventListener("click", function () {
      photosEl.querySelectorAll(".ucard-check:checked").forEach(function (c) { c.checked = false; });
      syncToolbar();
    });

    runBtn.addEventListener("click", function () {
      var ids = selectedIds();
      if (!ids.length) return;
      var removeBg = document.getElementById("process-remove-bg").checked;
      var enhance = document.getElementById("process-enhance").checked;
      if (!removeBg && !enhance) return;
      runBtn.disabled = true;
      fetch(apiUrl("/process"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ photo_ids: ids, remove_bg: removeBg, enhance: enhance }),
      })
        .then(function (r) { return r.json(); })
        .then(function (data) {
          runBtn.disabled = false;
          applyPhotos(data);
        });
    });

    // ---- per-card actions ---------------------------------------------------

    photosEl.addEventListener("click", function (e) {
      var card = e.target.closest(".ucard");
      if (!card) return;
      var id = card.dataset.id;
      if (e.target.closest(".pin-photo")) {
        fetch(apiUrl("/pin"), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ photo_id: id }),
        }).then(function (r) { return r.json(); }).then(applyPhotos);
      } else if (e.target.closest(".revert-photo")) {
        fetch(apiUrl("/photo/" + id + "/revert"), { method: "POST" })
          .then(function (r) { return r.json(); }).then(applyPhotos);
      } else if (e.target.closest(".dismiss-photo")) {
        fetch(apiUrl("/photo/" + id + "/dismiss"), { method: "POST" })
          .then(function (r) { return r.json(); }).then(applyPhotos);
      }
    });

    // ---- add more photos ---------------------------------------------------

    var addForm = document.getElementById("add-photos-form");
    var addDrop = document.getElementById("file-drop");
    if (addForm && addDrop) {
      var addBtn = document.getElementById("add-photos-btn");
      var addErrsEl = document.getElementById("add-photos-errors");

      var picker = window.PhotoPicker.init({
        drop: addDrop,
        input: document.getElementById("file-input"),
        previews: document.getElementById("file-previews"),
        cameraBtn: document.getElementById("camera-btn"),
        cameraInput: document.getElementById("camera-input"),
        onChange: function (files) {
          addBtn.disabled = !files.length;
          addBtn.textContent = files.length ? "Add photos (" + files.length + ")" : "Add photos";
        },
      });

      addForm.addEventListener("submit", function (e) {
        e.preventDefault();
        var files = picker.getFiles();
        if (!files.length) return;
        addErrsEl.hidden = true;
        addBtn.disabled = true;
        addBtn.textContent = "Adding…";

        // One photo per request (Cloud Run caps a request at 32MB); the
        // grid refreshes after each one lands.
        var done = 0;
        function fail(message) {
          addErrsEl.textContent = message + (done ? " (" + done + " added)" : "");
          addErrsEl.hidden = false;
          addBtn.disabled = false;
          addBtn.textContent = "Add photos";
        }
        function addNext(i) {
          if (i >= files.length) return; // picker is empty by now
          // (picker.remove's onChange re-enables the button — keep it off
          // until the whole batch is through)
          addBtn.disabled = true;
          addBtn.textContent = "Adding " + (i + 1) + " of " + files.length + "…";
          var body = new FormData();
          body.append("photos", files[i], files[i].name);
          fetch(addForm.action, {
            method: "POST",
            body: body,
            headers: { "X-Requested-With": "fetch" },
          })
            .then(function (r) {
              if (r.status === 413) return { ok: false, data: { error: files[i].name + " is too large to upload." } };
              return r.json().then(function (data) { return { ok: r.ok, data: data }; });
            })
            .then(function (result) {
              if (!result.ok) {
                fail(result.data.error || "Couldn't add photos — try again.");
                return;
              }
              done++;
              picker.remove(files[i]); // so a retry after a failure skips it
              applyPhotos(result.data);
              addNext(i + 1);
            })
            .catch(function () {
              fail("Couldn't add photos — check the server and try again.");
            });
        }
        addNext(0);
      });
    }
  });
})();
