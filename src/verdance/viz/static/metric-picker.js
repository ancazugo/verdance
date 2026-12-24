/* The lists of metrics and palettes, and the explanation every metric name carries. The words come from the server. */
"use strict";

/* ---------- explanations ---------- */

const tip = Object.assign(document.createElement("div"), { id: "tip", hidden: true });
tip.setAttribute("role", "tooltip");
document.body.append(tip);
let tipFor = null, tipTimer = null, tipPinned = false;

/**
 * Show a metric's explanation next to an element: beside it when there is room, else under or over it.
 * With `besideOnly` it stays hidden where there is no room beside, so it never covers the list it explains.
 */
function openTip(anchor, metric, besideOnly = false) {
  clearTimeout(tipTimer);
  tipFor?.removeAttribute("aria-describedby");
  tipFor = anchor;
  anchor.setAttribute("aria-describedby", "tip");
  const line = (cls, text) => Object.assign(document.createElement("p"), { className: cls, textContent: text });
  const { what, how, source, read } = metric.explain;
  const parts = [line("tip-title", metric.label), line("", what)];
  for (const [name, text] of [[T("ui.tip.how"), how], [T("ui.tip.source"), source], [T("ui.tip.read"), read]]) {
    if (!text) continue;
    const p = line("tip-part", text);
    p.prepend(Object.assign(document.createElement("b"), { textContent: name }), " ");
    parts.push(p);
  }
  tip.replaceChildren(...parts);
  tip.hidden = false;
  placeTip(besideOnly);
}

function placeTip(besideOnly) {
  const anchor = tipFor;
  const a = anchor.getBoundingClientRect(), t = tip.getBoundingClientRect(), gap = 8;
  const clamp = (v, max) => Math.max(gap, Math.min(v, max - gap));
  let left = a.right + gap, top = a.top;
  if (left + t.width > innerWidth - gap) left = a.left - gap - t.width;
  if (left < gap && besideOnly) return closeTip();
  if (left < gap) {
    left = a.left;
    top = a.bottom + gap + t.height > innerHeight ? a.top - gap - t.height : a.bottom + gap;
  }
  tip.style.left = `${clamp(left, innerWidth - t.width)}px`;
  tip.style.top = `${clamp(top, innerHeight - t.height)}px`;
}

function closeTip() {
  clearTimeout(tipTimer);
  tipFor?.removeAttribute("aria-describedby");
  tipFor = null;
  tipPinned = false;
  tip.hidden = true;
}

/** Let an element explain a metric on hover, keyboard focus or tap. Returns the element. */
function explained(element, metric) {
  if (!metric || !metric.explain) return element;
  element.classList.add("explained");
  if (element.tabIndex < 0) element.tabIndex = 0;
  const later = (ms, then) => { clearTimeout(tipTimer); tipTimer = setTimeout(then, ms); };
  element.addEventListener("pointerenter", e => { if (e.pointerType === "mouse" && !tipPinned) later(120, () => openTip(element, metric)); });
  element.addEventListener("pointerleave", e => { if (e.pointerType === "mouse" && !tipPinned) later(150, closeTip); });
  element.addEventListener("focus", () => openTip(element, metric));
  element.addEventListener("blur", closeTip);
  element.addEventListener("click", () => { openTip(element, metric); tipPinned = true; });
  return element;
}

// the text can be read with the pointer on it
tip.addEventListener("pointerenter", () => clearTimeout(tipTimer));
tip.addEventListener("pointerleave", () => { if (!tipPinned) closeTip(); });
document.addEventListener("pointerdown", e => { if (tipFor && !tipFor.contains(e.target) && !tip.contains(e.target)) closeTip(); });
document.addEventListener("scroll", e => {
  if (tip.contains(e.target)) return;
  if (tipFor?.closest("[role=listbox]")) placeTip(true); // the list scrolls to the option it highlights
  else closeTip();
}, true);
document.addEventListener("keydown", e => {
  if (e.key !== "Escape" || tip.hidden || document.querySelector("[role=listbox]")) return;
  closeTip();
  e.stopPropagation(); // the first Escape closes the explanation, the next one what is under it
}, true);

/* ---------- lists ---------- */

/** The metric list: hidden metrics can be the current one but are not offered. */
function metricPicker(container, metrics, current, onPick) {
  const chosen = metrics.find(m => m.name === current);
  const button = listPicker(container, metrics, current, onPick, "metric");
  if (chosen && chosen.basis !== "pixel") { // satellite figures are all of one kind
    container.append(Object.assign(document.createElement("p"), { id: "metric-kind", className: "hint", textContent: chosen.group }));
    button.setAttribute("aria-describedby", "metric-kind");
  }
}

/** A name with, for a palette, a strip of its colours. */
function namedItem(element, item) {
  element.textContent = item.label;
  if (item.colors) element.append(rampPreview(item.colors));
  return element;
}

/**
 * A button naming the current item, which opens the list of them under their group headings.
 * An item has a `name`, `label` and `group`, and may have an explanation (`explain`) or `colors`.
 * The element with the id `<id>-label` names the list.
 */
function listPicker(container, items, current, onPick, id) {
  const offered = items.filter(m => !m.hidden);
  const chosen = items.find(m => m.name === current);
  const button = Object.assign(document.createElement("button"), { type: "button", id: `${id}-button`, className: "picker-button" });
  button.append(namedItem(Object.assign(document.createElement("span"), { id: `${id}-current` }), chosen || { label: T("ui.no_results") }));
  button.setAttribute("aria-haspopup", "listbox");
  button.setAttribute("aria-expanded", "false");
  button.setAttribute("aria-labelledby", `${id}-label ${id}-current`);
  button.disabled = !offered.length;
  const hadFocus = container.contains(document.activeElement); // picking a metric draws the button again
  container.replaceChildren(button);
  if (hadFocus) button.focus();

  let list = null, options = [], active = -1;

  function highlight(i, scroll = true) {
    active = Math.max(0, Math.min(options.length - 1, i));
    options.forEach((o, j) => o.classList.toggle("active", j === active));
    const option = options[active];
    list.setAttribute("aria-activedescendant", option.id);
    if (scroll) option.scrollIntoView({ block: "nearest" });
    if (offered[active].explain) openTip(option, offered[active], true);
  }

  function close(refocus) {
    if (!list) return;
    document.removeEventListener("pointerdown", outside, true);
    window.removeEventListener("resize", closeQuietly);
    const old = list;
    list = null;
    old.remove();
    button.setAttribute("aria-expanded", "false");
    closeTip();
    if (refocus) button.focus();
  }
  const closeQuietly = () => close(false);
  const outside = e => { if (!list.contains(e.target) && !button.contains(e.target) && !tip.contains(e.target)) close(false); };

  function pick(i) {
    close(true);
    if (offered[i].name !== current) onPick(offered[i].name);
  }

  function open() {
    list = Object.assign(document.createElement("div"), { className: "picker-list", tabIndex: -1 });
    list.setAttribute("role", "listbox");
    list.setAttribute("aria-labelledby", `${id}-label`);
    options = [];
    let group = null;
    offered.forEach((m, i) => {
      if (!group || group.dataset.group !== m.group) {
        group = document.createElement("div");
        group.dataset.group = m.group;
        group.setAttribute("role", "group");
        group.setAttribute("aria-label", m.group);
        group.append(Object.assign(document.createElement("div"), { className: "picker-group", textContent: m.group }));
        list.append(group);
      }
      const option = namedItem(Object.assign(document.createElement("div"), { id: `${id}-option-${i}`, className: "picker-option" }), m);
      option.setAttribute("role", "option");
      option.setAttribute("aria-selected", String(m.name === current));
      // moving the mouse highlights; a list scrolling under a still mouse does not
      option.addEventListener("pointermove", e => { if (e.pointerType === "mouse" && i !== active) highlight(i, false); });
      option.addEventListener("click", () => pick(i));
      group.append(option);
      options.push(option);
    });
    document.body.append(list);
    const b = button.getBoundingClientRect();
    const below = innerHeight - b.bottom - 8, above = b.top - 8;
    const up = below < 320 && above > below;
    Object.assign(list.style, {
      left: `${b.left}px`, width: `${b.width}px`, maxHeight: `${up ? above : below}px`,
      ...(up ? { bottom: `${innerHeight - b.top}px` } : { top: `${b.bottom - 1}px` }),
    });
    button.setAttribute("aria-expanded", "true");
    document.addEventListener("pointerdown", outside, true);
    window.addEventListener("resize", closeQuietly);
    list.addEventListener("keydown", e => {
      const move = { ArrowDown: active + 1, ArrowUp: active - 1, Home: 0, End: options.length - 1 }[e.key];
      if (move !== undefined) highlight(move);
      else if (e.key === "Enter" || e.key === " ") pick(active);
      else if (e.key === "Escape") close(true);
      else if (e.key === "Tab") return close(true);
      else return;
      e.preventDefault();
      e.stopPropagation();
    });
    list.focus({ preventScroll: true });
    highlight(Math.max(0, offered.findIndex(m => m.name === current)));
  }

  button.addEventListener("click", () => (list ? close(true) : open()));
  button.addEventListener("keydown", e => {
    if (list || !["ArrowDown", "ArrowUp"].includes(e.key)) return;
    e.preventDefault();
    open();
  });
  return button;
}
