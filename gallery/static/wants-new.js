(function () {
  "use strict";

  // Add-a-want page: PhotoPicker handles file picking/previews; edit.js
  // wires the label fields (name/tags/notes). Saving itself has no
  // processing pipeline (unlike Add Items), but it's still a network
  // round trip per want — so instead of blocking the form on each submit,
  // each save is fired into a small in-page queue and the form resets
  // immediately, letting wants be added back to back without waiting for
  // the previous one to finish.

  function isHeic(file) {
    return /image\/hei[cf]/.test(file.type) || /\.hei[cf]$/i.test(file.name);
  }

  document.addEventListener("DOMContentLoaded", function () {
    var form = document.querySelector(".edit-form");
    var drop = document.getElementById("file-drop");
    if (!form || !drop) return; // not the add-a-want page

    var nameInput = form.querySelector(".name-input");
    var errsEl = document.getElementById("want-errors");
    var queueEl = document.getElementById("want-queue");

    var picker = window.PhotoPicker.init({
      drop: drop,
      input: document.getElementById("file-input"),
      previews: document.getElementById("file-previews"),
      cameraBtn: document.getElementById("camera-btn"),
      cameraInput: document.getElementById("camera-input"),
    });

    var nextId = 1;

    function addQueueEntry(label, thumbUrl) {
      var id = "wq" + nextId++;
      var item = document.createElement("div");
      item.className = "want-queue-item";
      item.dataset.id = id;

      if (thumbUrl) {
        var img = document.createElement("img");
        img.className = "want-queue-thumb";
        img.src = thumbUrl;
        item.appendChild(img);
      } else {
        var chip = document.createElement("span");
        chip.className = "want-queue-thumb want-queue-thumb-chip";
        chip.textContent = "📷";
        item.appendChild(chip);
      }

      var info = document.createElement("div");
      info.className = "want-queue-info";
      var nameEl = document.createElement("div");
      nameEl.className = "want-queue-name";
      nameEl.textContent = label;
      var statusEl = document.createElement("div");
      statusEl.className = "want-queue-status";
      statusEl.innerHTML = '<span class="spinner"></span> Saving…';
      info.appendChild(nameEl);
      info.appendChild(statusEl);
      item.appendChild(info);

      var actions = document.createElement("div");
      actions.className = "want-queue-actions";
      item.appendChild(actions);

      queueEl.appendChild(item);
      queueEl.hidden = false;

      return {
        setSaved: function (url) {
          item.classList.add("status-ok");
          statusEl.className = "want-queue-status ok";
          statusEl.textContent = "Saved";
          if (url) {
            var link = document.createElement("a");
            link.className = "btn-small";
            link.href = url;
            link.textContent = "View";
            actions.appendChild(link);
          }
          var dismiss = document.createElement("button");
          dismiss.type = "button";
          dismiss.className = "btn-small";
          dismiss.textContent = "Dismiss";
          dismiss.addEventListener("click", remove);
          actions.appendChild(dismiss);
          setTimeout(remove, 4000);
        },
        setFailed: function (message, retry) {
          item.classList.add("status-error");
          statusEl.className = "want-queue-status err";
          statusEl.textContent = message || "Couldn't save";
          actions.innerHTML = "";
          var retryBtn = document.createElement("button");
          retryBtn.type = "button";
          retryBtn.className = "btn-small";
          retryBtn.textContent = "Retry";
          retryBtn.addEventListener("click", function () {
            statusEl.className = "want-queue-status";
            statusEl.innerHTML = '<span class="spinner"></span> Saving…';
            actions.innerHTML = "";
            item.classList.remove("status-error");
            retry();
          });
          var dismiss = document.createElement("button");
          dismiss.type = "button";
          dismiss.className = "btn-small";
          dismiss.textContent = "Dismiss";
          dismiss.addEventListener("click", remove);
          actions.appendChild(retryBtn);
          actions.appendChild(dismiss);
        },
      };

      function remove() {
        if (thumbUrl) URL.revokeObjectURL(thumbUrl);
        item.remove();
        if (!queueEl.children.length) queueEl.hidden = true;
      }
    }

    function postJson(url, body) {
      return fetch(url, {
        method: "POST",
        body: body,
        headers: { "X-Requested-With": "fetch" },
      }).then(function (r) {
        if (r.status === 413) return { ok: false, data: { error: "A photo is too large to upload." } };
        return r.json().then(function (data) { return { ok: r.ok, data: data }; });
      });
    }

    // One want = the fields plus its first photo (creates it), then each
    // remaining photo in its own request: Cloud Run caps a request at
    // 32MB, which a handful of full-size phone photos can pass together.
    // `state` survives a Retry, so a retry resumes where it stopped
    // instead of creating a duplicate want.
    function submitWant(state, entry) {
      var step;
      if (!state.url) {
        var body = new FormData();
        state.fields.forEach(function (kv) { body.append(kv[0], kv[1]); });
        body.append("photos", state.files[0], state.files[0].name);
        step = postJson(form.action, body).then(function (result) {
          if (!result.ok) throw new Error(result.data.error || "Couldn't save");
          state.url = result.data.url;
          state.files = state.files.slice(1);
        });
      } else {
        step = Promise.resolve();
      }

      step
        .then(function addNext() {
          if (!state.files.length) return;
          var body = new FormData();
          body.append("photos", state.files[0], state.files[0].name);
          return postJson(state.url + "/photos", body).then(function (result) {
            if (!result.ok) throw new Error(result.data.error || "Couldn't add a photo");
            state.files = state.files.slice(1);
            return addNext();
          });
        })
        .then(function () { entry.setSaved(state.url); })
        .catch(function (err) {
          var msg = err && err.message && err.message !== "Failed to fetch"
            ? err.message : "Couldn't save — check the server and try again.";
          if (state.url) msg += " (saved; some photos still to add)";
          entry.setFailed(msg, function () { submitWant(state, entry); });
        });
    }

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

      var label = (nameInput.value || "").trim() || "Untitled want";
      var thumbFile = files.filter(function (f) { return !isHeic(f); })[0];
      var thumbUrl = thumbFile ? URL.createObjectURL(thumbFile) : null;

      var fields = [];
      new FormData(form).forEach(function (value, key) {
        if (key !== "photos") fields.push([key, value]);
      });

      var entry = addQueueEntry(label, thumbUrl);
      submitWant({ fields: fields, files: files, url: null }, entry);

      // Reset for the next want — the save above continues in the
      // background, so there's nothing to wait on here.
      form.reset();
      picker.clear();
      if (window.EditForm) window.EditForm.reset();
      nameInput.focus();
    });
  });
})();
