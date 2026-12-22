(function () {
  "use strict";

  // Add-items page: file picking with previews, and a background upload
  // queue so batches can be added back to back. The processing queue
  // lives on its own page — see queue.js.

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

    // ---- background upload queue ---------------------------------------
    //
    // Submitting hands the picked photos to this queue and resets the form
    // straight away, so the next batch can be picked while earlier ones
    // are still uploading. Photos go up one request each (Cloud Run caps a
    // request at 32MB), two at a time.

    var CONCURRENCY = 2;
    var jobs = [];      // { file, fields } waiting to send
    var active = 0;
    var sent = 0;       // photos accepted by the server this session
    var failed = [];    // { file, fields, error } — kept for Retry

    function renderStatus() {
      var waiting = jobs.length + active;
      if (waiting) {
        successEl.innerHTML = '<span class="spinner"></span> Uploading ' + waiting +
          " photo" + (waiting === 1 ? "" : "s") + "…" +
          (sent ? " (" + sent + " added so far)" : "");
        successEl.hidden = false;
      } else if (sent) {
        successEl.innerHTML = sent + " photo" + (sent === 1 ? "" : "s") +
          " added — processing. <a href=\"/upload/queue\">View queue →</a>";
        successEl.hidden = false;
      } else {
        successEl.hidden = true;
      }

      if (failed.length) {
        errsEl.textContent = failed
          .map(function (f) { return f.file.name + ": " + f.error; })
          .join(" · ") + " ";
        var retry = document.createElement("button");
        retry.type = "button";
        retry.className = "btn-small";
        retry.textContent = "Retry " + (failed.length === 1 ? "it" : "all " + failed.length);
        retry.addEventListener("click", function () {
          var again = failed;
          failed = [];
          again.forEach(function (f) { jobs.push({ file: f.file, fields: f.fields }); });
          pump();
        });
        errsEl.appendChild(retry);
        errsEl.hidden = false;
      } else {
        errsEl.hidden = true;
      }
    }

    function send(job) {
      var body = new FormData();
      job.fields.forEach(function (kv) { body.append(kv[0], kv[1]); });
      body.append("photos", job.file, job.file.name);
      return fetch("/upload", {
        method: "POST",
        body: body,
        headers: { "X-Requested-With": "fetch" },
      })
        .then(function (r) {
          if (r.status === 413) throw new Error("photo is too large to upload");
          return r.json();
        })
        .then(function (data) {
          sent += (data.created || []).length;
          (data.errors || []).forEach(function (err) {
            failed.push({ file: job.file, fields: job.fields, error: err.error });
          });
        })
        .catch(function (err) {
          failed.push({
            file: job.file,
            fields: job.fields,
            error: (err && err.message && err.message.indexOf("too large") >= 0)
              ? err.message : "upload failed — check your connection",
          });
        });
    }

    function pump() {
      while (active < CONCURRENCY && jobs.length) {
        active++;
        send(jobs.shift()).then(function () {
          active--;
          pump();
          renderStatus();
        });
      }
      renderStatus();
    }

    window.addEventListener("beforeunload", function (e) {
      if (jobs.length || active) {
        e.preventDefault();
        e.returnValue = ""; // "Leave site? Uploads in progress"
      }
    });

    form.addEventListener("submit", function (e) {
      e.preventDefault();
      if (!fileStore.length) return;

      // Snapshot the options as they are now: the form is reset (and may
      // be changed for the next batch) before these finish uploading.
      var fields = [];
      new FormData(form).forEach(function (value, key) {
        if (key !== "photos") fields.push([key, value]);
      });
      fileStore.forEach(function (f) { jobs.push({ file: f, fields: fields }); });

      fileStore = [];
      var message = form.querySelector('textarea[name="message"]');
      if (message) message.value = ""; // per-batch guidance
      syncFiles();
      pump();
    });
  });
})();
