/* heliopuddle UI enhancements (docs/design/ui.md, JavaScript).
 *
 * Every page works without this file. It adds:
 *   - typeahead under the header search box (/search/suggest fragments);
 *   - the in-page file inspector on the Files page (/files/{id}/inspector fragments);
 *   - the column chooser (rewrites columns= and reloads);
 *   - resizing the Files table's path column (remembered in localStorage);
 *   - the file preview, fetched after the file page has loaded (/files/{id}/preview);
 *   - keeping what indexing is doing up to date (/index-status fragments);
 *   - closing <details> menus on an outside click or Escape, and confirm prompts.
 * Vanilla JavaScript, no build step, no framework.
 */
(function () {
  "use strict";

  /* --- menus ----------------------------------------------------------------- */

  function openMenus() {
    return Array.prototype.slice.call(document.querySelectorAll("details.menu[open]"));
  }

  document.addEventListener("click", function (event) {
    openMenus().forEach(function (menu) {
      if (!menu.contains(event.target)) menu.removeAttribute("open");
    });
  });

  document.addEventListener("toggle", function (event) {
    var menu = event.target;
    if (!(menu instanceof HTMLDetailsElement) || !menu.classList.contains("menu") || !menu.open) return;
    openMenus().forEach(function (other) {
      if (other !== menu && !other.contains(menu)) other.removeAttribute("open");
    });
    var first = menu.querySelector(".menu-panel input:not([type=hidden]), .menu-panel select");
    if (first && menu.classList.contains("chip-add")) first.focus();
  }, true);

  document.addEventListener("keydown", function (event) {
    if (event.key !== "Escape") return;
    openMenus().forEach(function (menu) {
      menu.removeAttribute("open");
      var summary = menu.querySelector("summary");
      if (summary && menu.contains(document.activeElement)) summary.focus();
    });
  });

  /* --- confirm prompts and openers --------------------------------------------------- */

  document.addEventListener("submit", function (event) {
    var form = event.target;
    var message = form.getAttribute && form.getAttribute("data-confirm");
    if (message && !window.confirm(message)) event.preventDefault();
  });

  function openTarget(id) {
    var target = document.getElementById(id);
    if (target && target.tagName === "DETAILS") target.open = true;
    return target;
  }

  document.addEventListener("click", function (event) {
    var opener = event.target.closest("[data-open]");
    if (!opener) return;
    var target = openTarget(opener.getAttribute("data-open"));
    if (target) {
      event.preventDefault();
      target.scrollIntoView({ behavior: "smooth", block: "start" });
      history.replaceState(null, "", "#" + target.id);
    }
  });

  if (location.hash.length > 1) openTarget(decodeURIComponent(location.hash.slice(1)));

  /* --- live fragments ------------------------------------------------------------------ */

  /* Elements with data-live=<url> are fetched again, one request for all with the same url,
   * every data-refresh seconds, and replaced by id if they changed. Hidden pages wait, and
   * errors make the page wait longer and say so. Being signed out ends it: following the
   * redirect would start a login that nobody sees. */
  var announcer = null;

  function announce(text) {
    if (!announcer) return;
    announcer.textContent = text;
  }

  function stateOf(element) {
    var pill = element.querySelector(".pill");
    return pill ? pill.textContent.replace(/ \d+%/, "") : "";
  }

  function replaceLive(old, fresh) {
    var opened = old.querySelector("details[open]");
    var details = fresh.querySelector("details");
    if (opened && details) details.open = true;
    if (old.outerHTML === fresh.outerHTML) return;
    var focusable = "a, summary";
    var focused = Array.prototype.indexOf.call(
      old.querySelectorAll(focusable), document.activeElement
    );
    var list = old.querySelector("details ul");
    var scrolled = list ? list.scrollTop : 0;
    if (stateOf(old) !== stateOf(fresh)) {
      announce(fresh.getAttribute("data-name") + ": " + stateOf(fresh));
    }
    old.replaceWith(fresh);
    if (focused >= 0 && fresh.querySelectorAll(focusable)[focused]) {
      fresh.querySelectorAll(focusable)[focused].focus({ preventScroll: true });
    }
    list = fresh.querySelector("details ul");
    if (list) list.scrollTop = scrolled;
  }

  function keepLive(url) {
    var failures = 0;
    var updated = new Date();

    function shown() {
      return Array.prototype.filter.call(
        document.querySelectorAll("[data-live]"),
        function (element) { return element.getAttribute("data-live") === url; }
      );
    }
    function note(text) {
      shown().forEach(function (element) {
        var line = element.querySelector(".ix-note");
        if (!line) {
          line = document.createElement("p");
          line.className = "ix-note small muted";
          element.appendChild(line);
        }
        line.textContent = text;
      });
      announce(text);
    }
    function wait() {
      var elements = shown();
      if (!elements.length) return;
      var seconds = Math.min.apply(null, elements.map(function (element) {
        return Math.max(2, Number(element.getAttribute("data-refresh")) || 30);
      }));
      seconds = Math.min(300, seconds * Math.pow(2, failures)) * (1 + Math.random() / 5);
      setTimeout(ask, seconds * 1000);
    }
    function ask() {
      if (document.hidden) { wait(); return; }
      fetch(url, {
        credentials: "same-origin",
        redirect: "manual",
        headers: { Accept: "text/html" }
      })
        .then(function (response) {
          if (response.type === "opaqueredirect" || response.status === 401) {
            note("You are signed out, so this no longer updates. Reload the page to sign in.");
            return null;
          }
          if (!response.ok) throw new Error("live " + response.status);
          return response.text().then(function (html) {
            var holder = document.createElement("div");
            holder.innerHTML = html;
            holder.querySelectorAll("[data-live]").forEach(function (fresh) {
              var old = document.getElementById(fresh.id);
              if (old) replaceLive(old, fresh);
            });
            failures = 0;
            updated = new Date();
            wait();
          });
        })
        .catch(function () {
          failures += 1;
          if (failures === 2) note("Not updated since " + updated.toLocaleTimeString() + ".");
          wait();
        });
    }
    wait();
  }

  var liveUrls = [];
  document.querySelectorAll("[data-live]").forEach(function (element) {
    var url = element.getAttribute("data-live");
    if (liveUrls.indexOf(url) < 0) liveUrls.push(url);
  });
  if (liveUrls.length) {
    announcer = document.createElement("div");
    announcer.className = "visually-hidden";
    announcer.setAttribute("role", "status");
    document.body.appendChild(announcer);
    liveUrls.forEach(keepLive);
  }

  /* --- typeahead ----------------------------------------------------------------------- */

  var input = document.getElementById("hp-search");
  var box = document.getElementById("hp-suggest");
  if (input && box) {
    var form = input.form;
    var timer = null;
    var controller = null;
    var active = -1;
    var lastQuery = "";

    var items = function () {
      return Array.prototype.slice.call(box.querySelectorAll("a.res"));
    };
    var show = function (visible) {
      box.hidden = !visible;
      input.setAttribute("aria-expanded", visible ? "true" : "false");
      if (!visible) {
        active = -1;
        input.removeAttribute("aria-activedescendant");
      }
    };
    var highlight = function (index) {
      var list = items();
      if (!list.length) return;
      active = (index + list.length) % list.length;
      list.forEach(function (item, i) {
        item.classList.toggle("active", i === active);
        item.setAttribute("aria-selected", i === active ? "true" : "false");
        if (!item.id) item.id = "hp-suggest-" + i;
      });
      input.setAttribute("aria-activedescendant", list[active].id);
      list[active].scrollIntoView({ block: "nearest" });
    };
    var fetchSuggestions = function () {
      var q = input.value.trim();
      if (q.length < 2) {
        lastQuery = "";
        show(false);
        return;
      }
      if (q === lastQuery && box.innerHTML) {
        show(true);
        return;
      }
      lastQuery = q;
      if (controller) controller.abort();
      controller = typeof AbortController === "function" ? new AbortController() : null;
      var params = new URLSearchParams({ q: q });
      var scope = form.querySelector("input[name=project]");
      if (scope && scope.value) params.set("project", scope.value);
      fetch(form.getAttribute("data-suggest") + "?" + params.toString(), {
        credentials: "same-origin",
        headers: { Accept: "text/html" },
        signal: controller ? controller.signal : undefined
      })
        .then(function (response) {
          if (!response.ok || response.redirected) throw new Error("suggest " + response.status);
          return response.text();
        })
        .then(function (html) {
          if (input.value.trim() !== q) return;
          box.innerHTML = html;
          active = -1;
          show(html.trim().length > 0 && document.activeElement === input);
        })
        .catch(function () { /* typeahead is optional: keep the plain form */ });
    };

    input.addEventListener("input", function () {
      clearTimeout(timer);
      timer = setTimeout(fetchSuggestions, 180);
    });
    input.addEventListener("focus", function () {
      if (input.value.trim().length >= 2) fetchSuggestions();
    });
    input.addEventListener("keydown", function (event) {
      if (event.key === "ArrowDown") {
        event.preventDefault();
        if (box.hidden) fetchSuggestions();
        else highlight(active + 1);
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        highlight(active - 1);
      } else if (event.key === "Enter" && !box.hidden && active >= 0) {
        event.preventDefault();
        window.location.assign(items()[active].href);
      } else if (event.key === "Escape") {
        show(false);
      }
    });
    document.addEventListener("click", function (event) {
      if (!form.contains(event.target)) show(false);
    });
    form.addEventListener("focusout", function () {
      setTimeout(function () {
        if (!form.contains(document.activeElement)) show(false);
      }, 120);
    });
  }

  /* --- inspector ----------------------------------------------------------------------- */

  var aside = document.getElementById("inspector");
  if (aside) {
    var layout = aside.closest(".files-layout");
    var pending = null;

    var markRow = function (fileId) {
      document.querySelectorAll(".ft tr.row").forEach(function (row) {
        var on = fileId !== null && row.getAttribute("data-file") === String(fileId);
        row.classList.toggle("sel", on);
        if (on) row.setAttribute("aria-selected", "true");
        else row.removeAttribute("aria-selected");
      });
    };
    var pageUrl = function (fileId) {
      var url = new URL(window.location.href);
      if (fileId === null) url.searchParams.delete("file");
      else url.searchParams.set("file", String(fileId));
      url.hash = "";
      return url;
    };
    var close = function () {
      aside.hidden = true;
      aside.innerHTML = "";
      if (layout) layout.classList.remove("has-inspector");
      markRow(null);
      history.replaceState(null, "", pageUrl(null).toString());
    };
    var open = function (link) {
      var fragment = link.getAttribute("data-inspect");
      var match = /\/files\/(\d+)\/inspector$/.exec(fragment);
      if (!match) return false;
      var fileId = match[1];
      var target = pageUrl(fileId);
      if (pending) pending.abort();
      pending = typeof AbortController === "function" ? new AbortController() : null;
      aside.classList.add("loading");
      fetch(fragment + "?back=" + encodeURIComponent(target.search.slice(1)), {
        credentials: "same-origin",
        headers: { Accept: "text/html" },
        signal: pending ? pending.signal : undefined
      })
        .then(function (response) {
          if (!response.ok || response.redirected) throw new Error("inspector " + response.status);
          return response.text();
        })
        .then(function (html) {
          aside.innerHTML = html;
          aside.hidden = false;
          aside.classList.remove("loading");
          if (layout) layout.classList.add("has-inspector");
          markRow(fileId);
          history.replaceState(null, "", target.toString());
          if (window.matchMedia("(max-width: 900px)").matches) {
            aside.scrollIntoView({ behavior: "smooth", block: "start" });
          }
        })
        .catch(function (error) {
          aside.classList.remove("loading");
          if (error && error.name === "AbortError") return;
          window.location.assign(link.href);
        });
      return true;
    };

    document.addEventListener("click", function (event) {
      if (event.defaultPrevented || event.button !== 0) return;
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      var closer = event.target.closest("[data-close]");
      if (closer && aside.contains(closer)) {
        event.preventDefault();
        close();
        return;
      }
      var link = event.target.closest("a[data-inspect]");
      if (!link) {
        var row = event.target.closest(".ft tr.row");
        if (!row || event.target.closest("a, button, input, select, label, form, summary")) return;
        link = row.querySelector("a[data-inspect]");
        if (!link) return;
      }
      if (open(link)) event.preventDefault();
    });
  }

  /* --- file preview ----------------------------------------------------------------------- */

  document.querySelectorAll("[data-preview]").forEach(function (box) {
    var src = box.getAttribute("data-preview");
    box.classList.add("loading");
    fetch(src, { credentials: "same-origin", headers: { Accept: "text/html" } })
      .then(function (response) {
        if (!response.ok || response.redirected) throw new Error("preview " + response.status);
        return response.text();
      })
      .then(function (html) {
        box.innerHTML = html;
        box.removeAttribute("data-preview");
        box.classList.remove("loading");
      })
      .catch(function () {
        box.classList.remove("loading"); /* keep the "Show preview" link */
      });
  });

  /* --- column chooser -------------------------------------------------------------------- */

  document.querySelectorAll("form[data-columns]").forEach(function (chooser) {
    var boxes = Array.prototype.slice.call(chooser.querySelectorAll("input[name=col]"));
    var limit = function () {
      var checked = boxes.filter(function (b) { return b.checked; }).length;
      boxes.forEach(function (b) { b.disabled = !b.checked && checked >= 6; });
    };
    var apply = function () {
      var url = new URL(chooser.action, window.location.href);
      chooser.querySelectorAll("input[type=hidden]").forEach(function (field) {
        url.searchParams.append(field.name, field.value);
      });
      var chosen = boxes.filter(function (b) { return b.checked; }).map(function (b) { return b.value; });
      url.searchParams.set("columns", chosen.length ? chosen.join(",") : "-");
      window.location.assign(url.toString());
    };
    limit();
    boxes.forEach(function (b) {
      b.addEventListener("change", limit); /* applied only on "Apply" */
    });
    chooser.addEventListener("submit", function (event) {
      event.preventDefault();
      apply();
    });
  });

  /* --- path column width ---------------------------------------------------------------- */

  var PATH_WIDTH_KEY = "hp.files.pathWidth";
  var PATH_WIDTH_MIN = 160;
  var PATH_WIDTH_MAX = 2400;
  var PATH_WIDTH_STEP = 40;

  var clampWidth = function (width) {
    return Math.round(Math.min(PATH_WIDTH_MAX, Math.max(PATH_WIDTH_MIN, width)));
  };
  var savedWidth = function () {
    try {
      var stored = parseInt(window.localStorage.getItem(PATH_WIDTH_KEY), 10);
      return isNaN(stored) ? null : clampWidth(stored);
    } catch (error) {
      return null; /* storage blocked: use the stylesheet default */
    }
  };
  var saveWidth = function (width) {
    try {
      window.localStorage.setItem(PATH_WIDTH_KEY, String(width));
    } catch (error) { /* not remembered, still applied */ }
  };

  document.querySelectorAll("[data-col-resize]").forEach(function (handle) {
    var table = handle.closest("table");
    var header = handle.parentElement;
    if (!table || !header) return;
    var setWidth = function (width, save) {
      var clamped = clampWidth(width);
      table.style.setProperty("--path-w", clamped + "px");
      table.classList.add("path-sized");
      handle.setAttribute("aria-valuenow", String(clamped));
      if (save) saveWidth(clamped);
    };
    var current = function () {
      return header.getBoundingClientRect().width;
    };
    handle.setAttribute("aria-valuemin", String(PATH_WIDTH_MIN));
    handle.setAttribute("aria-valuemax", String(PATH_WIDTH_MAX));
    var stored = savedWidth();
    if (stored !== null) setWidth(stored, false);
    handle.hidden = false;

    handle.addEventListener("pointerdown", function (event) {
      if (event.button !== 0) return;
      event.preventDefault();
      var startX = event.clientX;
      var startWidth = current();
      handle.setPointerCapture(event.pointerId);
      handle.classList.add("dragging");
      document.body.classList.add("resizing-col");
      var move = function (moveEvent) {
        setWidth(startWidth + moveEvent.clientX - startX, false);
      };
      var stop = function () {
        handle.removeEventListener("pointermove", move);
        handle.removeEventListener("pointerup", stop);
        handle.removeEventListener("pointercancel", stop);
        handle.classList.remove("dragging");
        document.body.classList.remove("resizing-col");
        setWidth(current(), true);
      };
      handle.addEventListener("pointermove", move);
      handle.addEventListener("pointerup", stop);
      handle.addEventListener("pointercancel", stop);
    });
    /* A click on the handle must not sort or select anything behind it. */
    handle.addEventListener("click", function (event) { event.stopPropagation(); });
    handle.addEventListener("dblclick", function () {
      var widest = PATH_WIDTH_MIN;
      table.querySelectorAll("td.col-path").forEach(function (cell) {
        var content = cell.querySelector(".path-cell");
        var style = window.getComputedStyle(cell);
        var width = parseFloat(style.paddingLeft) + parseFloat(style.paddingRight) + 2;
        /* Each part clips its own overflow, so its scrollWidth is its full text. */
        if (content) {
          content.querySelectorAll(".path-link .dir, .path-link .name").forEach(function (part) {
            width += Math.ceil(part.getBoundingClientRect().width) + part.scrollWidth - part.clientWidth;
          });
          content.querySelectorAll(".pill").forEach(function (pill) { width += pill.offsetWidth + 6; });
        }
        widest = Math.max(widest, width);
      });
      setWidth(Math.ceil(widest), true);
    });
    handle.addEventListener("keydown", function (event) {
      var step = event.shiftKey ? PATH_WIDTH_STEP * 4 : PATH_WIDTH_STEP;
      if (event.key === "ArrowRight") setWidth(current() + step, true);
      else if (event.key === "ArrowLeft") setWidth(current() - step, true);
      else return;
      event.preventDefault();
    });
  });
})();
