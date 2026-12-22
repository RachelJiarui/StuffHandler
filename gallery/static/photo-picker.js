// Shared file-drop + camera + preview widget (drag/drop, mobile camera
// capture one shot at a time, dedup, removable previews). Used wherever a
// page needs to accumulate a pending batch of photos before submitting —
// see wants-new.js and want-detail.js.
window.PhotoPicker = (function () {
  "use strict";

  function isHeic(file) {
    return /image\/hei[cf]/.test(file.type) || /\.hei[cf]$/i.test(file.name);
  }

  function fileKey(f) {
    return f.name + "|" + f.size + "|" + f.lastModified;
  }

  // opts: { drop, input, previews, cameraBtn, cameraInput, onChange }
  // cameraBtn/cameraInput are optional (skip camera support on that page).
  function init(opts) {
    var drop = opts.drop;
    var input = opts.input;
    var previews = opts.previews;
    var onChange = opts.onChange || function () {};
    var fileStore = [];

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
          // Previews sit inside the file-drop <label>; stop the click from
          // also opening the file picker.
          e.preventDefault();
          e.stopPropagation();
          fileStore.splice(i, 1);
          syncFiles();
        });
        item.appendChild(rm);
        previews.appendChild(item);
      });
      onChange(fileStore);
    }

    function addFiles(list) {
      Array.prototype.forEach.call(list, function (f) {
        var dup = fileStore.some(function (g) { return fileKey(g) === fileKey(f); });
        if (!dup) fileStore.push(f);
      });
      syncFiles();
    }

    input.addEventListener("change", function () {
      addFiles(input.files);
      input.value = ""; // harvested; also lets re-picking the same file fire change
    });

    if (opts.cameraBtn && opts.cameraInput) {
      var camBtn = opts.cameraBtn;
      var camInput = opts.cameraInput;
      if (/iPhone|iPad|iPod|Android/i.test(navigator.userAgent)) camBtn.hidden = false;
      camBtn.addEventListener("click", function () { camInput.click(); });
      camInput.addEventListener("change", function () {
        addFiles(camInput.files);
        camInput.value = "";
      });
    }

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

    return {
      getFiles: function () { return fileStore.slice(); },
      clear: function () { fileStore = []; syncFiles(); },
      remove: function (file) {
        fileStore = fileStore.filter(function (g) { return fileKey(g) !== fileKey(file); });
        syncFiles();
      },
    };
  }

  return { init: init };
})();
