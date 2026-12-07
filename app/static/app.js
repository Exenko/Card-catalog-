// Theme toggle -- remembers the choice per browser.
(function () {
  var btn = document.getElementById("theme-toggle");
  if (!btn) return;
  btn.addEventListener("click", function () {
    var root = document.documentElement;
    var current = root.getAttribute("data-theme");
    if (!current) {
      current = window.matchMedia("(prefers-color-scheme: dark)").matches
        ? "dark" : "light";
    }
    var next = current === "dark" ? "light" : "dark";
    root.setAttribute("data-theme", next);
    try { localStorage.setItem("cc-theme", next); } catch (e) {}
  });
})();

// Text that wraps instead of scrolling sideways: any [data-grow] textarea
// grows to fit what's in it, so a long URL or a paragraph of notes is all
// visible at once.
(function () {
  function grow(el) {
    el.style.height = "auto";
    el.style.height = Math.max(el.scrollHeight, 38) + "px";
  }
  function attach(el) {
    if (el.ccGrow) return;
    el.ccGrow = true;
    el.addEventListener("input", function () { grow(el); });
    grow(el);
  }
  window.ccGrowAll = function (root) {
    (root || document).querySelectorAll("textarea[data-grow]").forEach(attach);
  };
  window.ccGrowAll(document);
  // A collapsed <details> measures as zero height, so re-measure on opening.
  document.querySelectorAll("details").forEach(function (d) {
    d.addEventListener("toggle", function () { window.ccGrowAll(d); });
  });
})();

// Repeatable link rows on the artist form. The URL is a textarea so a long
// shop link wraps onto a second line rather than scrolling out of sight.
(function () {
  var list = document.getElementById("link-list");
  var add = document.getElementById("add-link");
  if (!list || !add) return;

  function blankRow(label, url) {
    var row = document.createElement("div");
    row.className = "link-row";
    row.innerHTML =
      '<input type="text" name="link_label" placeholder="Label (Shop, Instagram...)">' +
      '<textarea name="link_url" rows="1" data-grow spellcheck="false" ' +
      'placeholder="https://..."></textarea>' +
      '<button type="button" class="btn btn-sm btn-danger remove-link" ' +
      'aria-label="Remove this link">Remove</button>';
    if (label) row.children[0].value = label;
    if (url) row.children[1].value = url;
    return row;
  }
  add.addEventListener("click", function () {
    var row = blankRow();
    list.appendChild(row);
    window.ccGrowAll(row);
    row.children[1].focus();
  });
  list.addEventListener("click", function (e) {
    if (e.target.classList.contains("remove-link")) {
      e.target.closest(".link-row").remove();
    }
  });
  window.ccAddLink = function (label, url) {
    var row = blankRow(label, url);
    list.appendChild(row);
    window.ccGrowAll(row);
  };
})();

// Tags as chips. Without JavaScript the field is an ordinary comma-separated
// text input; with it, each tag becomes a removable chip and the tags already
// in the library are offered as one-click chips to reuse.
(function () {
  var entry = document.getElementById("f-tags-entry");
  var chips = document.getElementById("tag-chips");
  if (!entry || !chips) return;

  var hidden = document.createElement("input");
  hidden.type = "hidden";
  hidden.name = "tags";
  hidden.id = "f-tags";
  entry.removeAttribute("name");       // the hidden field carries the value now
  entry.parentNode.insertBefore(hidden, entry);

  var pool = Array.prototype.map.call(
    document.querySelectorAll("#tag-pool option"),
    function (o) { return o.value; }).filter(Boolean);

  var suggest = document.createElement("div");
  suggest.className = "chips";
  suggest.setAttribute("aria-label", "Tags you have used before");
  entry.parentNode.insertBefore(suggest, entry.nextSibling);

  var chosen = [];

  function chip(name, remove) {
    var el = document.createElement("span");
    el.className = "chip-tag";
    el.appendChild(document.createTextNode(name));
    var x = document.createElement("button");
    x.type = "button";
    x.setAttribute("aria-label", (remove ? "Remove tag " : "Add tag ") + name);
    x.textContent = remove ? "×" : "+";
    x.addEventListener("click", function () {
      if (remove) { drop(name); } else { take(name); }
      entry.focus();
    });
    el.appendChild(x);
    return el;
  }

  function render() {
    hidden.value = chosen.join(", ");
    chips.innerHTML = "";
    chips.hidden = chosen.length === 0;
    chosen.forEach(function (t) { chips.appendChild(chip(t, true)); });

    suggest.innerHTML = "";
    var left = pool.filter(function (t) { return chosen.indexOf(t) === -1; })
                   .slice(0, 10);
    left.forEach(function (t) { suggest.appendChild(chip(t, false)); });
    suggest.hidden = left.length === 0;
  }

  function take(raw) {
    (raw || "").split(",").forEach(function (part) {
      var t = part.trim().replace(/\s+/g, " ");
      if (t && chosen.indexOf(t) === -1) chosen.push(t);
    });
    render();
  }
  function drop(name) {
    chosen = chosen.filter(function (t) { return t !== name; });
    render();
  }

  take(entry.value);
  entry.value = "";

  entry.addEventListener("keydown", function (e) {
    if (e.key === "Enter" || e.key === ",") {
      e.preventDefault();
      take(entry.value);
      entry.value = "";
    } else if (e.key === "Backspace" && !entry.value && chosen.length) {
      e.preventDefault();
      drop(chosen[chosen.length - 1]);
    }
  });
  // Picking from the browser's suggestion list fires input, not keydown.
  entry.addEventListener("input", function () {
    if (entry.value.indexOf(",") !== -1) {
      take(entry.value);
      entry.value = "";
    }
  });
  entry.addEventListener("blur", function () {
    if (entry.value.trim()) { take(entry.value); entry.value = ""; }
  });
  entry.placeholder = "Type a tag and press Enter";
  var hint = document.getElementById("tag-hint");
  if (hint) {
    hint.textContent = "Enter or a comma turns what you typed into a chip. "
      + "Click a chip below to reuse a tag you already have.";
  }
  window.ccSetTags = function (list) { take((list || []).join(",")); };
  render();
})();

// Two-sided scan with a crop you can take over by hand.
//
// The server keeps each uploaded photo whole while the form is open, so the
// corners can be moved, the crop reset, the photo rotated, or the whole shot
// thrown away and replaced -- all without leaving the page, and every re-cut
// comes off the original rather than a crop of a crop.
(function () {
  var section = document.getElementById("scan-section");
  if (!section) return;

  var status = document.getElementById("ocr-status");
  var bust = 0;
  var sides = {};

  Array.prototype.forEach.call(section.querySelectorAll(".scan-side"), function (root) {
    sides[root.getAttribute("data-side")] = {
      root: root,
      file: null,
      token: "",
      auto: null,        // corners the detector found, for "Auto crop"
      quad: null,        // corners in use ("null" = the whole photo)
      rotate: 0,
      edit: null,        // corners being dragged in the editor
      handles: [],
      el: function (role) { return root.querySelector('[data-role="' + role + '"]'); }
    };
  });

  function qs(url) { return url + (url.indexOf("?") === -1 ? "?" : "&") + "v=" + (++bust); }

  function setField(name, value, onlyIfEmpty) {
    var el = document.querySelector('[name="' + name + '"]');
    if (!el || !value) return false;
    if (onlyIfEmpty && el.value.trim()) return false;
    el.value = value;
    if (el.tagName === "TEXTAREA" && window.ccGrowAll) window.ccGrowAll(el.parentNode);
    return true;
  }

  // ---- preview -------------------------------------------------------
  // kind: "good" a confident crop, "shaky" a crop worth checking,
  // "plain" the whole photo, "wait" still scanning.
  function showPreview(s, kind, label, src, alt) {
    var box = s.el("preview");
    box.innerHTML = "";
    var img = document.createElement("img");
    img.src = src;
    img.alt = alt;
    var tag = document.createElement("span");
    tag.className = "tag" + (kind === "good" ? ""
                           : kind === "shaky" ? " warn" : " plain");
    tag.textContent = label;
    box.appendChild(img);
    box.appendChild(tag);
    s.el("stage").hidden = false;
    s.el("input-wrap").hidden = true;
    if (s.el("saved")) s.el("saved").hidden = true;
  }

  function paint(s, info) {
    s.token = info.token;
    // The server is holding this photo now, so don't post the file a second
    // time when the form is submitted.
    var pick = s.el("pick");
    if (pick) { try { pick.value = ""; } catch (e) {} }
    s.quad = info.quad;
    s.rotate = info.rotate || 0;
    s.w = info.width;
    s.h = info.height;
    s.originalUrl = info.original_url;
    s.el("token").value = info.token;
    var kind = !info.cropped ? "plain" : info.unsure ? "shaky" : "good";
    var label = kind === "good" ? "cropped to the card"
              : kind === "shaky" ? "cropped — worth a check"
              : info.quad === null && info.confidence === 0
                ? "no card found, kept whole" : "whole photo";
    if (s.rotate) label += " · turned " + s.rotate + "°";
    showPreview(s, kind, label, qs(info.crop_url),
                (info.cropped ? "Cropped " : "Whole photo of the ")
                + s.root.getAttribute("data-side") + " of the card");

    // Say so in words as well as colour -- the two badge colours are not
    // separable for everyone.
    var nudge = s.el("nudge");
    if (nudge) {
      if (kind === "shaky") {
        nudge.textContent = "The corners here were a guess. Open Edit crop if "
          + "it grabbed the wrong thing.";
        nudge.hidden = false;
      } else if (kind === "plain" && info.quad === null && info.confidence === 0) {
        nudge.textContent = "No card-shaped outline stood out, so the whole "
          + "photo was kept. Edit crop lets you place the corners yourself.";
        nudge.hidden = false;
      } else {
        nudge.hidden = true;
      }
    }
  }

  // ---- talking to the server ----------------------------------------
  function recrop(s, body) {
    body.token = s.token;
    return fetch("/recrop", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    }).then(function (r) { return r.json(); }).then(function (d) {
      if (d.error) { status.textContent = d.error; return null; }
      paint(s, d);
      return d;
    }).catch(function () {
      status.textContent = "Couldn't reach the server to re-cut that photo.";
      return null;
    });
  }

  function scan() {
    var any = false;
    var body = new FormData();
    ["front", "back"].forEach(function (k) {
      var s = sides[k];
      if (!s || !s.file) return;
      any = true;
      body.append(k, s.file);
      if (s.token) body.append(k + "_token", s.token);
    });
    if (!any) return;
    var toggle = document.getElementById("autocrop");
    body.append("autocrop", toggle && !toggle.checked ? "0" : "1");

    status.innerHTML = '<span class="spinner"></span>Reading the card…';
    fetch("/scan", { method: "POST", body: body })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d.error && !d.sides) { status.textContent = "Couldn't read it: " + d.error; return; }
        var got = d.sides || {};
        var problems = [];
        ["front", "back"].forEach(function (k) {
          var s = sides[k];
          if (!s || !s.file) return;
          var info = got[k];
          if (!info) return;
          if (info.error) { problems.push(k + ": " + info.error); return; }
          paint(s, info);
          s.auto = info.quad;
        });

        var filled = [];
        if (setField("name", d.name, true)) {
          filled.push("name");
          if (window.ccCheckPool) window.ccCheckPool();
        }
        if (setField("handle", d.handle, true)) filled.push("handle");
        if (setField("shop_name", d.shop_name, true)) filled.push("shop");
        if (d.tags && d.tags.length) {
          if (window.ccSetTags) { window.ccSetTags(d.tags); filled.push("tags"); }
          else if (setField("tags", d.tags.join(", "), true)) { filled.push("tags"); }
        }
        setField("ocr_text", d.raw_text || "", false);

        if (d.links && d.links.length && window.ccAddLink) {
          var seen = Array.prototype.map.call(
            document.querySelectorAll('[name="link_url"]'),
            function (i) { return i.value.trim().toLowerCase(); });
          var added = 0;
          d.links.forEach(function (l) {
            if (seen.indexOf(l.url.toLowerCase()) === -1) {
              window.ccAddLink(l.label, l.url);
              seen.push(l.url.toLowerCase());
              added++;
            }
          });
          if (added) {
            document.querySelectorAll("#link-list .link-row").forEach(function (row) {
              if (!row.children[1].value.trim()) row.remove();
            });
            filled.push(added + (added === 1 ? " link" : " links"));
          }
        }
        if (d.email) {
          var notes = document.querySelector('[name="notes"]');
          if (notes && notes.value.indexOf(d.email) === -1) {
            notes.value = (notes.value ? notes.value + "\n" : "") + d.email;
            if (window.ccGrowAll) window.ccGrowAll(notes.parentNode);
            filled.push("email");
          }
        }

        var raw = document.getElementById("ocr-raw");
        if (raw) raw.textContent = d.raw_text || "(nothing readable)";
        var rawBox = document.getElementById("ocr-raw-box");
        if (rawBox) rawBox.hidden = !d.raw_text;

        var msg = filled.length
          ? "Filled in " + filled.join(", ") + ". Check it over before saving."
          : "Couldn't make out any fields — the raw text is below, and you "
            + "can type the details in.";
        if (!sides.back.file && sides.front.file) {
          msg += " Add the back too — that's usually where the links are.";
        }
        if (problems.length) msg += " (" + problems.join("; ") + ")";
        status.textContent = msg;
      })
      .catch(function () { status.textContent = "Scan request failed."; });
  }

  // ---- the crop editor ----------------------------------------------
  function defaultQuad() {
    return [[0.08, 0.08], [0.92, 0.08], [0.92, 0.92], [0.08, 0.92]];
  }
  var CORNERS = ["top left", "top right", "bottom right", "bottom left"];

  function placeHandles(s) {
    s.handles.forEach(function (h, i) {
      h.style.left = (s.edit[i][0] * 100) + "%";
      h.style.top = (s.edit[i][1] * 100) + "%";
    });
    var poly = s.el("poly");
    if (poly) {
      poly.setAttribute("points", s.edit.map(function (p) {
        return (p[0] * 100).toFixed(2) + "," + (p[1] * 100).toFixed(2);
      }).join(" "));
    }
  }

  function buildHandles(s) {
    if (s.handles.length) return;
    var canvas = s.el("canvas");
    for (var i = 0; i < 4; i++) {
      (function (idx) {
        var h = document.createElement("button");
        h.type = "button";
        h.className = "crop-handle";
        h.setAttribute("aria-label", CORNERS[idx] + " corner");
        canvas.appendChild(h);
        s.handles.push(h);

        function move(e) {
          var box = canvas.getBoundingClientRect();
          s.edit[idx] = [
            Math.min(1, Math.max(0, (e.clientX - box.left) / box.width)),
            Math.min(1, Math.max(0, (e.clientY - box.top) / box.height))
          ];
          placeHandles(s);
        }
        h.addEventListener("pointerdown", function (e) {
          e.preventDefault();
          h.setPointerCapture(e.pointerId);
          h.addEventListener("pointermove", move);
        });
        h.addEventListener("pointerup", function (e) {
          h.removeEventListener("pointermove", move);
          try { h.releasePointerCapture(e.pointerId); } catch (err) {}
        });
        h.addEventListener("keydown", function (e) {
          var step = e.shiftKey ? 0.04 : 0.008;
          var dx = e.key === "ArrowLeft" ? -step : e.key === "ArrowRight" ? step : 0;
          var dy = e.key === "ArrowUp" ? -step : e.key === "ArrowDown" ? step : 0;
          if (!dx && !dy) return;
          e.preventDefault();
          s.edit[idx] = [
            Math.min(1, Math.max(0, s.edit[idx][0] + dx)),
            Math.min(1, Math.max(0, s.edit[idx][1] + dy))
          ];
          placeHandles(s);
        });
      })(i);
    }
  }

  function openEditor(s) {
    if (!s.token) return;
    s.edit = (s.quad || s.auto || defaultQuad()).map(function (p) { return [p[0], p[1]]; });
    s.el("full").src = qs(s.originalUrl);
    s.el("editor").hidden = false;
    s.el("stage").hidden = true;
    buildHandles(s);
    placeHandles(s);
    s.handles[0].focus();
  }

  function closeEditor(s) {
    s.el("editor").hidden = true;
    // Only bring the preview back if there is still a photo to preview.
    s.el("stage").hidden = !s.token;
  }

  // ---- taking a photo in, and throwing one away ----------------------
  function accept(s, file) {
    if (!file) return;
    if (!/^image\//.test(file.type)) {
      status.textContent = "That file isn't an image.";
      return;
    }
    s.file = file;
    showPreview(s, "wait", "scanning…", URL.createObjectURL(file),
                "The " + s.root.getAttribute("data-side")
                + " of the card, being read");
    scan();
  }

  function unstage(s) {
    var token = s.token;
    s.token = ""; s.file = null; s.quad = null; s.auto = null; s.rotate = 0;
    s.el("token").value = "";
    s.el("preview").innerHTML = "";
    closeEditor(s);                   // token is already cleared, so it hides
    s.el("stage").hidden = true;
    var pick = s.el("pick");
    if (pick) pick.value = "";
    var saved = s.el("saved");
    var flag = s.el("remove-flag");
    if (saved && !(flag && flag.checked)) {
      saved.hidden = false;
      s.el("input-wrap").hidden = true;
    } else {
      s.el("input-wrap").hidden = false;
    }
    if (token) {
      fetch("/unstage", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: token })
      }).catch(function () {});
    }
    status.textContent = "Removed that photo. Drop another whenever you like.";
  }

  function recropSaved(s) {
    // The full photo was kept when this card was saved, so the crop can be
    // redone from the real shot instead of from the crop.
    var artist = s.root.closest("form").getAttribute("action").split("/").pop();
    var side = s.root.getAttribute("data-side");
    status.innerHTML = '<span class="spinner"></span>Opening the original\u2026';
    fetch("/artists/" + artist + "/restage/" + side, { method: "POST" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d.error) { status.textContent = d.error; return; }
        paint(s, d);
        s.auto = d.quad;
        status.textContent = "Drag the corners, then use these corners to save "
          + "the new crop.";
        openEditor(s);
      })
      .catch(function () {
        status.textContent = "Couldn't reach the server for that photo.";
      });
  }

  function forgetSaved(s) {
    s.el("remove-flag").checked = true;
    var saved = s.el("saved");
    if (saved) saved.hidden = true;
    var wrap = s.el("input-wrap");
    wrap.hidden = false;

    var note = document.createElement("div");
    note.className = "note warn";
    note.style.marginBottom = ".5rem";
    note.appendChild(document.createTextNode(
      "This photo goes when you save. "));
    var undo = document.createElement("button");
    undo.type = "button";
    undo.className = "btn btn-sm";
    undo.textContent = "Keep it";
    undo.addEventListener("click", function () {
      s.el("remove-flag").checked = false;
      note.remove();
      if (saved) saved.hidden = false;
      wrap.hidden = true;
    });
    note.appendChild(undo);
    wrap.parentNode.insertBefore(note, wrap);
  }

  // ---- wiring --------------------------------------------------------
  Object.keys(sides).forEach(function (key) {
    var s = sides[key];
    var pick = s.el("pick");
    var drop = s.el("drop");
    var label = s.el("remove-label");
    if (label) label.hidden = true;   // the Remove button drives it instead

    // With JavaScript the dashed zone is the control; the plain file input is
    // only there for browsers that never ran this script.
    if (pick) {
      pick.classList.remove("plain-pick");
      pick.hidden = true;
      pick.addEventListener("change", function () { accept(s, pick.files[0]); });
    }
    if (drop) {
      ["dragenter", "dragover"].forEach(function (ev) {
        drop.addEventListener(ev, function (e) {
          e.preventDefault(); drop.classList.add("hot");
        });
      });
      ["dragleave", "drop"].forEach(function (ev) {
        drop.addEventListener(ev, function (e) {
          e.preventDefault(); drop.classList.remove("hot");
        });
      });
      drop.addEventListener("drop", function (e) {
        if (e.dataTransfer.files && e.dataTransfer.files.length) {
          accept(s, e.dataTransfer.files[0]);
        }
      });
    }

    s.root.addEventListener("click", function (e) {
      var btn = e.target.closest("[data-act]");
      if (!btn || !s.root.contains(btn)) return;
      var act = btn.getAttribute("data-act");
      if (act === "crop") { openEditor(s); }
      else if (act === "cancel") { closeEditor(s); }
      else if (act === "apply") {
        recrop(s, { quad: s.edit, source: "manual" });
        closeEditor(s);
      }
      else if (act === "auto") { recrop(s, { quad: s.auto }); }
      else if (act === "whole") { recrop(s, { quad: null }); }
      else if (act === "rotate") { recrop(s, { rotate: (s.rotate + 90) % 360 }); }
      else if (act === "remove") { unstage(s); }
      else if (act === "recrop-saved") { recropSaved(s); }
      else if (act === "forget") { forgetSaved(s); }
      else if (act === "replace") {
        s.el("input-wrap").hidden = false;
        if (pick) pick.click();
      }
    });
  });

  // Changing the crop setting re-reads whatever has already been dropped.
  var toggle = document.getElementById("autocrop");
  if (toggle) toggle.addEventListener("change", scan);

  // Shared with the camera: hand it a File and it behaves like a dropped one.
  window.ccAcceptShot = function (side, file) {
    var s = sides[side];
    if (s) accept(s, file);
  };
  window.ccSides = function () { return Object.keys(sides); };
})();

// Take both sides with the camera, in one go.
//
// The point is that scanning a card is one motion: open the camera, shoot the
// front, flip the card, shoot the back, done -- no going to the photos app, no
// picking two files, no upload step. Each shot is handed straight to the same
// pipeline a dropped file uses, so it is cropped and read on the way in.
//
// getUserMedia only exists in a secure context. Over plain http on a tailnet
// IP it is simply absent, so the button is only offered when it will work and
// the file inputs get capture="environment" instead -- which still opens the
// camera on a phone, just via the system camera app.
(function () {
  var bar = document.getElementById("shoot-bar");
  var panel = document.getElementById("shooter");
  if (!bar || !panel) return;

  var video = document.getElementById("shoot-video");
  var title = document.getElementById("shoot-title");
  var hint = document.getElementById("shoot-hint");
  var flash = document.getElementById("shoot-flash");
  var flipBtn = document.getElementById("shoot-flip");

  var canShoot = !!(window.isSecureContext && navigator.mediaDevices
                    && navigator.mediaDevices.getUserMedia);

  if (!canShoot) {
    // No live camera here, but the phone's own camera is one tap away.
    document.querySelectorAll('[data-role="pick"]').forEach(function (input) {
      input.setAttribute("capture", "environment");
    });
    var note = document.getElementById("shoot-note");
    if (note && !window.isSecureContext && location.hostname !== "localhost") {
      bar.hidden = false;
      document.getElementById("shoot-open").hidden = true;
      note.textContent = "Tapping a side opens your phone's camera directly. "
        + "A live two-shot camera needs an https address — `tailscale serve` "
        + "gives the server one.";
    }
    return;
  }

  bar.hidden = false;

  var stream = null;
  var facing = "environment";
  var queue = [];
  var busy = false;

  function setSide(side) {
    title.textContent = side === "front" ? "Front of the card" : "Back of the card";
    hint.textContent = side === "front"
      ? "Fill the frame with the card. It gets straightened and cropped after "
        + "the shot, so a bit of table around it is fine."
      : "Now flip the card over. This side usually carries the links.";
  }

  function open() {
    queue = window.ccSides ? window.ccSides().slice() : ["front", "back"];
    start();
  }

  function start() {
    if (!queue.length) { close(); return; }
    setSide(queue[0]);
    panel.hidden = false;
    document.body.classList.add("shooting");
    if (stream) return;
    navigator.mediaDevices.getUserMedia({
      video: { facingMode: { ideal: facing },
               width: { ideal: 1920 }, height: { ideal: 1440 } },
      audio: false
    }).then(function (s) {
      stream = s;
      video.srcObject = s;
      if (navigator.mediaDevices.enumerateDevices) {
        navigator.mediaDevices.enumerateDevices().then(function (ds) {
          var cams = ds.filter(function (d) { return d.kind === "videoinput"; });
          flipBtn.hidden = cams.length < 2;
        }).catch(function () {});
      }
    }).catch(function (err) {
      close();
      var status = document.getElementById("ocr-status");
      if (status) {
        status.textContent = err && err.name === "NotAllowedError"
          ? "The camera was blocked. Allow camera access for this site, or drop "
            + "a photo in instead."
          : "Couldn't open the camera. Drop a photo in instead.";
      }
    });
  }

  function stop() {
    if (stream) {
      stream.getTracks().forEach(function (t) { t.stop(); });
      stream = null;
    }
    video.srcObject = null;
  }

  function close() {
    panel.hidden = true;
    document.body.classList.remove("shooting");
    stop();
  }

  function snap() {
    if (busy || !stream || !queue.length) return;
    var side = queue[0];
    var w = video.videoWidth, h = video.videoHeight;
    if (!w || !h) return;
    busy = true;

    var canvas = document.createElement("canvas");
    canvas.width = w;
    canvas.height = h;
    canvas.getContext("2d").drawImage(video, 0, 0, w, h);
    flash.classList.add("on");
    setTimeout(function () { flash.classList.remove("on"); }, 160);

    canvas.toBlob(function (blob) {
      busy = false;
      if (!blob) return;
      var file = new File([blob], "card-" + side + ".jpg", { type: "image/jpeg" });
      if (window.ccAcceptShot) window.ccAcceptShot(side, file);
      queue.shift();
      if (queue.length) {
        setSide(queue[0]);
      } else {
        close();
      }
    }, "image/jpeg", 0.92);
  }

  document.getElementById("shoot-open").addEventListener("click", open);
  panel.addEventListener("click", function (e) {
    var btn = e.target.closest("[data-shoot]");
    if (!btn) return;
    var act = btn.getAttribute("data-shoot");
    if (act === "snap") { snap(); }
    else if (act === "close") { close(); }
    else if (act === "skip") {
      queue.shift();
      if (queue.length) { setSide(queue[0]); } else { close(); }
    } else if (act === "flip") {
      facing = facing === "environment" ? "user" : "environment";
      stop();
      start();
    }
  });
  document.addEventListener("keydown", function (e) {
    if (panel.hidden) return;
    if (e.key === "Escape") { close(); }
    else if (e.key === " " || e.key === "Enter") {
      if (document.activeElement && document.activeElement.closest("[data-shoot]")) return;
      e.preventDefault();
      snap();
    }
  });
  window.addEventListener("pagehide", stop);
})();

// "Someone here already scanned this one."
//
// Typing a name, or having OCR fill one in, checks the shared pool for an
// artist this person doesn't hold yet. Adding theirs beats scanning the same
// card twice -- it already has the photos, links and tags.
(function () {
  var box = document.getElementById("pool-hit");
  var name = document.getElementById("f-name");
  if (!box || !name) return;

  var timer = null, last = "";

  function render(matches) {
    if (!matches.length) { box.hidden = true; box.innerHTML = ""; return; }
    box.innerHTML = "";
    var intro = document.createElement("p");
    intro.style.margin = "0 0 .5rem";
    intro.innerHTML = matches.length === 1
      ? "<strong>This one may already be here.</strong>"
      : "<strong>These may already be here.</strong>";
    box.appendChild(intro);
    matches.forEach(function (m) {
      var row = document.createElement("div");
      row.className = "pool-row";
      if (m.thumb) {
        var img = document.createElement("img");
        img.src = "/uploads/" + m.thumb;
        img.alt = "";
        row.appendChild(img);
      }
      var who = document.createElement("div");
      who.innerHTML = "<strong></strong><br><span class=\"small muted\"></span>";
      who.querySelector("strong").textContent =
        m.name + (m.handle ? " (@" + m.handle + ")" : "");
      who.querySelector("span").textContent =
        m.who.join(" and ") + (m.who.length === 1 ? " has" : " have") + " this card";
      row.appendChild(who);
      var form = document.createElement("form");
      form.method = "post";
      form.action = "/artists/" + m.id + "/adopt";
      form.innerHTML = '<button type="submit" class="btn btn-sm btn-primary">'
        + "Add theirs instead</button>";
      row.appendChild(form);
      box.appendChild(row);
    });
    box.hidden = false;
  }

  function look() {
    var q = name.value.trim();
    if (q === last) return;
    last = q;
    if (q.length < 3) { render([]); return; }
    fetch("/api/pool?q=" + encodeURIComponent(q))
      .then(function (r) { return r.json(); })
      .then(function (d) { render(d.matches || []); })
      .catch(function () {});
  }

  name.addEventListener("input", function () {
    clearTimeout(timer);
    timer = setTimeout(look, 350);
  });
  window.ccCheckPool = look;
})();

// Copy-to-clipboard for the share link.
(function () {
  document.querySelectorAll("[data-copy]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var target = document.querySelector(btn.getAttribute("data-copy"));
      if (!target) return;
      target.select();
      var ok = false;
      try { ok = document.execCommand("copy"); } catch (e) {}
      if (navigator.clipboard) { navigator.clipboard.writeText(target.value); ok = true; }
      btn.textContent = ok ? "Copied" : "Press Ctrl+C";
      setTimeout(function () { btn.textContent = "Copy"; }, 1800);
    });
  });
})();

// Live budget meter on the wish list.
(function () {
  var input = document.getElementById("budget-input");
  if (!input) return;
  var form = input.closest("form");
  var t = null;
  input.addEventListener("input", function () {
    clearTimeout(t);
    t = setTimeout(function () { form.submit(); }, 600);
  });
})();
