(function () {
  "use strict";

  // Add-items page: file picking with previews and async submit. The
  // processing queue lives on its own page now — see queue.js.

  document.addEventListener("DOMContentLoaded", function () {
    var form = document.getElementById("upload-form");
    if (!form) return; // not the add-items page

    var input = document.getElementById("file-input");
    var drop = document.getElementById("file-drop");
    var previews = document.getElementById("file-previews");
    var btn = document.getElementById("upload-btn");
    var errsEl = document.getElementById("upload-errors");
    var successEl = document.getElementById("upload-success");
    var enhanceOpt = document.getElementById("opt-enhance");
    var messageField = document.getElementById("message-field");

    function syncMessageField() {
      messageField.hidden = !enhanceOpt.checked;
    }
    enhanceOpt.addEventListener("change", syncMessageField);
    syncMessageField();

    function isHeic(file) {
      return /image\/hei[cf]/.test(file.type) || /\.hei[cf]$/i.test(file.name);
    }

    // Pending files live in this array, not in the input: the camera hands
    // over one shot at a time and pickers replace their selection, so both
    // are harvested into here (deduped) and the input cleared. Submit sends
    // this list. With JS off the input keeps its files and the form posts
    // natively, so nothing breaks.
    var fileStore = [];

    function fileKey(f) {
      return f.name + "|" + f.size + "|" + f.lastModified;
    }

    function addFiles(list) {
      Array.prototype.forEach.call(list, function (f) {
        var dup = fileStore.some(function (g) { return fileKey(g) === fileKey(f); });
        if (!dup) fileStore.push(f);
      });
      syncFiles();
    }

    function syncFiles() {
      previews.innerHTML = "";
      fileStore.forEach(function (f, i) {
        var item = document.createElement("span");
        item.className = "file-preview-item";
        if (isHeic(f)) {
          // Browsers can't render HEIC in an <img> — show a name chip.
          var chip = document.createElement("span");
          chip.className = "file-preview-chip";
          chip.textContent = f.name;
          item.appendChild(chip);
        } else {
          var img = document.createElement("img");
          img.className = "file-preview";
          img.src = URL.createObjectURL(f);
          img.onload = function () { URL.revokeObjectURL(img.src); };
          item.appendChild(img);
        }
        var rm = document.createElement("button");
        rm.type = "button";
        rm.className = "file-preview-remove";
        rm.setAttribute("aria-label", "Remove " + f.name);
        rm.textContent = "×";
        rm.addEventListener("click", function (e) {
          // The previews sit inside the file-drop <label>; stop the click
          // from also opening the file picker.
          e.preventDefault();
          e.stopPropagation();
          fileStore.splice(i, 1);
          syncFiles();
        });
        item.appendChild(rm);
        previews.appendChild(item);
      });
      btn.disabled = !fileStore.length;
      btn.textContent = fileStore.length
        ? "Upload & process (" + fileStore.length + ")"
        : "Upload & process";
    }

    input.addEventListener("change", function () {
      addFiles(input.files);
      input.value = ""; // harvested; also lets re-picking the same file fire change
    });

    // Mobile devices get a button that opens the camera directly
    // (capture=environment = rear camera), one shot at a time.
    var camBtn = document.getElementById("camera-btn");
    var camInput = document.getElementById("camera-input");
    if (/iPhone|iPad|iPod|Android/i.test(navigator.userAgent)) camBtn.hidden = false;
    camBtn.addEventListener("click", function () { camInput.click(); });
    camInput.addEventListener("change", function () {
      addFiles(camInput.files);
      camInput.value = "";
    });

    drop.addEventListener("dragover", function (e) {
      e.preventDefault();
      drop.classList.add("dragover");
    });
    drop.addEventListener("dragleave", function () {
      drop.classList.remove("dragover");
    });
    drop.addEventListener("drop", function (e) {
      e.preventDefault();
      drop.classList.remove("dragover");
      if (e.dataTransfer.files.length) addFiles(e.dataTransfer.files);
    });

    form.addEventListener("submit", function (e) {
      e.preventDefault();
      if (!fileStore.length) return;
      btn.disabled = true;
      btn.textContent = "Uploading…";
      errsEl.hidden = true;
      successEl.hidden = true;

      // FormData(form) carries the option fields; the photos come from
      // fileStore (the input itself is always empty on the JS path).
      var body = new FormData(form);
      fileStore.forEach(function (f) { body.append("photos", f, f.name); });

      fetch("/upload", {
        method: "POST",
        body: body,
        headers: { "X-Requested-With": "fetch" },
      })
        .then(function (r) { return r.json(); })
        .then(function (data) {
          if (data.errors && data.errors.length) {
            errsEl.textContent = data.errors
              .map(function (err) { return err.filename + ": " + err.error; })
              .join(" · ");
            errsEl.hidden = false;
          }
          if (data.created && data.created.length) {
            successEl.innerHTML = data.created.length + " photo" +
              (data.created.length === 1 ? "" : "s") +
              " added — processing. <a href=\"/upload/queue\">View queue →</a>";
            successEl.hidden = false;
          }
          fileStore = [];
        })
        .catch(function () {
          errsEl.textContent = "Upload failed — check the server and try again.";
          errsEl.hidden = false;
        })
        .finally(syncFiles);
    });
  });
})();
