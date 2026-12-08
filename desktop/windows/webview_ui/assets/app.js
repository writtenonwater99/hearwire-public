/* Hearwire for Windows — WebView2 panel logic.
 *
 * A 1:1 port of the Mac SwiftUI panel: MacPanelRoot (header + pages), MacPlaybackHeading (hero),
 * MacVoiceWaveform (live ribbon), MacCaptionArea, MacInboxPreviewSection, MacSpeakerSection,
 * MacStripContent (compact strip), PerimeterLight + MacGlowState (speaking glow) and the Settings pages.
 *
 * Bridge contract: window.pywebview.api.<method>(...) for calls, window.__hwPush(type, payload) for pushes
 * ("meter", "state", "update"). No network, no CDN: everything here is local.
 */
(function () {
  "use strict";

  // ═══════════════════════════════════════ Utilities ═══════════════════════════════════════

  const $ = (sel, root) => (root || document).querySelector(sel);
  const clamp01 = (v) => (v < 0 ? 0 : v > 1 ? 1 : v);
  const num = (v, d) => (typeof v === "number" && isFinite(v) ? v : d);
  const str = (v) => (v == null ? "" : String(v)).trim();
  const REDUCED = window.matchMedia ? window.matchMedia("(prefers-reduced-motion: reduce)") : { matches: false };
  const DEMO = /[?&#]demo\b/.test(location.search + location.hash);

  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const k in attrs) {
        const v = attrs[k];
        if (v == null || v === false) continue;
        if (k === "class") node.className = v;
        else if (k === "text") node.textContent = v;
        else if (k === "html") node.innerHTML = v; // only ever used with our own static SVG strings
        else if (k === "style") node.style.cssText = v;
        else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
        else if (v === true) node.setAttribute(k, "");
        else node.setAttribute(k, v);
      }
    }
    for (const c of children) {
      if (c == null || c === false) continue;
      node.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    }
    return node;
  }

  /** A hub status code ("new_reply", "working") as a short word for a row. */
  function statusWord(v) {
    const t = str(v).replace(/[_-]+/g, " ");
    return t ? t.charAt(0).toUpperCase() + t.slice(1) : "";
  }

  function relTime(value) {
    if (!value) return "";
    let t = typeof value === "number" ? value : Date.parse(value);
    if (!isFinite(t)) return "";
    if (t < 1e12) t *= 1000; // seconds → ms
    const s = Math.max(0, (Date.now() - t) / 1000);
    if (s < 45) return "now";
    if (s < 3600) return Math.round(s / 60) + "m";
    if (s < 86400) return Math.round(s / 3600) + "h";
    return Math.round(s / 86400) + "d";
  }

  function prettyKey(k) {
    return String(k).replace(/[_-]+/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
  }

  // ═══════════════════════════════════════ Icons (crisp inline SVG) ═══════════════════════════════════════

  const S_ = 'xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"';
  const F_ = 'xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"';
  const ICON = {
    back: `<svg ${S_}><path d="M15 5l-7 7 7 7"/></svg>`,
    close: `<svg ${S_} stroke-width="2.1"><path d="M6.5 6.5l11 11M17.5 6.5l-11 11"/></svg>`,
    pin: `<svg ${S_}><path d="M9.2 3.8h5.6l-.9 5.1 3.3 3.2v1.7H6.8v-1.7l3.3-3.2z"/><path d="M12 13.8v6.4"/></svg>`,
    pinned: `<svg ${S_}><path d="M9.2 3.8h5.6l-.9 5.1 3.3 3.2v1.7H6.8v-1.7l3.3-3.2z" fill="currentColor"/><path d="M12 13.8v6.4"/></svg>`,
    collapse: `<svg ${S_} stroke-width="2"><path d="M4.5 13.5h6v6M19.5 10.5h-6v-6M10.5 13.5L4 20M13.5 10.5L20 4"/></svg>`,
    expand: `<svg ${S_} stroke-width="2"><path d="M14 4h6v6M10 20H4v-6M20 4l-6.5 6.5M4 20l6.5-6.5"/></svg>`,
    speaker: `<svg ${S_}><path d="M4 9.2h3.6L12.5 5v14l-4.9-4.2H4z" fill="currentColor"/><path d="M15.8 9a4.3 4.3 0 010 6M18.4 6.4a8 8 0 010 11.2"/></svg>`,
    speakerSlash: `<svg ${S_}><path d="M4 9.2h3.6L12.5 5v14l-4.9-4.2H4z" fill="currentColor"/><path d="M16 9.5l5 5M21 9.5l-5 5"/></svg>`,
    skip: `<svg ${F_}><path d="M5.5 5.6c0-.8.9-1.3 1.6-.8l8.6 6.4c.5.4.5 1.2 0 1.6l-8.6 6.4c-.7.5-1.6 0-1.6-.8z"/><rect x="16.6" y="5" width="2.6" height="14" rx="1.3"/></svg>`,
    threads: `<svg ${S_}><path d="M3.5 6.8A2.8 2.8 0 016.3 4h7.4a2.8 2.8 0 012.8 2.8v3.9a2.8 2.8 0 01-2.8 2.8H9.2L5.8 16v-2.6a2.8 2.8 0 01-2.3-2.7z"/><path d="M19 9.3a2.4 2.4 0 011.5 2.2v3.7a2.4 2.4 0 01-2 2.4v2.2l-3-2.2h-3.4a2.4 2.4 0 01-2.2-1.4"/></svg>`,
    bell: `<svg ${S_}><path d="M6 16.5v-5.2a6 6 0 0112 0v5.2l1.6 2H4.4z"/><path d="M10 20.8a2.1 2.1 0 004 0"/></svg>`,
    bellBadge: `<svg ${S_}><path d="M6 16.5v-5.2a6 6 0 0112 0v5.2l1.6 2H4.4z" fill="currentColor" fill-opacity=".18"/><path d="M10 20.8a2.1 2.1 0 004 0"/></svg>`,
    health: `<svg ${S_}><path d="M2.5 12.5h4l2.2-5.5 4.2 11 3-8 1.8 2.5h3.8"/></svg>`,
    gear: `<svg ${S_} stroke-width="1.7"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 00.3 1.8l.1.1a2 2 0 11-2.8 2.8l-.1-.1a1.7 1.7 0 00-1.8-.3 1.7 1.7 0 00-1 1.5v.2a2 2 0 11-4 0v-.1a1.7 1.7 0 00-1.1-1.5 1.7 1.7 0 00-1.8.3l-.1.1a2 2 0 11-2.8-2.8l.1-.1a1.7 1.7 0 00.3-1.8 1.7 1.7 0 00-1.5-1h-.2a2 2 0 110-4h.1a1.7 1.7 0 001.5-1.1 1.7 1.7 0 00-.3-1.8l-.1-.1a2 2 0 112.8-2.8l.1.1a1.7 1.7 0 001.8.3h.1a1.7 1.7 0 001-1.5v-.2a2 2 0 114 0v.1a1.7 1.7 0 001 1.5 1.7 1.7 0 001.8-.3l.1-.1a2 2 0 112.8 2.8l-.1.1a1.7 1.7 0 00-.3 1.8v.1a1.7 1.7 0 001.5 1h.2a2 2 0 110 4h-.1a1.7 1.7 0 00-1.5 1z"/></svg>`,
    chevUp: `<svg ${S_} stroke-width="2.4"><path d="M6.5 14.5L12 9l5.5 5.5"/></svg>`,
    check: `<svg ${S_} stroke-width="2.2"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>`,
    send: `<svg ${S_} stroke-width="2.2"><path d="M12 19V5.5M6.5 11L12 5.5 17.5 11"/></svg>`,
    warn: `<svg ${F_}><path d="M10.3 3.9a2 2 0 013.4 0l7.6 13.2a2 2 0 01-1.7 3H4.4a2 2 0 01-1.7-3z"/><path d="M12 9v4.5M12 16.6v.1" stroke="var(--tint-hex, #1E1828)" stroke-width="2" stroke-linecap="round"/></svg>`,
    wifiOff: `<svg ${S_}><path d="M3 3l18 18M8.5 16.4a5 5 0 017 0M5 12.9a10 10 0 015.3-2.7M19 12.9a10 10 0 00-2.3-1.6M2 9.4a15 15 0 015.2-3.1M22 9.4A15 15 0 0011.6 5"/><circle cx="12" cy="19.6" r=".9" fill="currentColor"/></svg>`,
    inboxEmpty: `<svg ${S_}><path d="M3.5 13.5l2.6-7.2A2 2 0 018 5h8a2 2 0 011.9 1.3l2.6 7.2V18a2 2 0 01-2 2h-13a2 2 0 01-2-2z"/><path d="M3.5 13.5h4.8l1.2 2.2h5l1.2-2.2h4.8"/></svg>`,
    shield: `<svg ${S_}><path d="M12 3l7.5 3v5.5c0 4.6-3.2 8.2-7.5 9.5-4.3-1.3-7.5-4.9-7.5-9.5V6z"/><path d="M8.8 12.2l2.2 2.2 4.3-4.6"/></svg>`,
    play: `<svg ${F_}><path d="M7 5.4c0-.8.9-1.3 1.6-.8l9.4 6.6c.6.4.6 1.3 0 1.7l-9.4 6.6c-.7.5-1.6 0-1.6-.8z"/></svg>`,
    refresh: `<svg ${S_}><path d="M19.5 12a7.5 7.5 0 11-2.2-5.3M19.5 4.5v4h-4"/></svg>`,
    download: `<svg ${S_}><path d="M12 4v11M7 10.5l5 5 5-5M5 19.5h14"/></svg>`,
    link: `<svg ${S_}><path d="M10 14a4 4 0 005.7 0l3-3a4 4 0 00-5.7-5.7l-1 1M14 10a4 4 0 00-5.7 0l-3 3a4 4 0 005.7 5.7l1-1"/></svg>`,
  };

  const OS = {
    windows: `<svg ${F_}><path d="M3 5.6l7.4-1v7H3zM11.5 4.4L21 3v8.6h-9.5zM3 12.6h7.4v7L3 18.5zM11.5 12.6H21V21l-9.5-1.3z"/></svg>`,
    mac: `<svg ${F_}><path d="M16.4 12.6c0-2.4 2-3.6 2.1-3.6-1.1-1.7-2.9-1.9-3.5-1.9-1.5-.2-2.9.9-3.7.9-.8 0-1.9-.9-3.2-.8-1.6 0-3.2 1-4 2.5-1.7 3-.4 7.4 1.2 9.8.8 1.2 1.8 2.5 3 2.4 1.2 0 1.7-.8 3.1-.8 1.5 0 1.9.8 3.2.8 1.3 0 2.2-1.2 3-2.4.9-1.4 1.3-2.7 1.3-2.8 0 0-2.5-1-2.5-3.9zM14 5.3c.7-.8 1.1-1.9 1-3-1 0-2.1.7-2.8 1.5-.6.7-1.2 1.8-1 2.9 1.1.1 2.1-.6 2.8-1.4z"/></svg>`,
    linux: `<svg ${S_}><rect x="3" y="4.5" width="18" height="15" rx="2.5"/><path d="M7 9.5l3 2.5-3 2.5M12.5 15h4.5"/></svg>`,
    phone: `<svg ${S_}><rect x="7" y="2.8" width="10" height="18.4" rx="2.6"/><path d="M11 18h2"/></svg>`,
    android: `<svg ${S_}><rect x="7" y="2.8" width="10" height="18.4" rx="2.6"/><path d="M11 18h2"/></svg>`,
    computer: `<svg ${S_}><rect x="3" y="4.5" width="18" height="12" rx="2"/><path d="M9 20h6M12 16.5V20"/></svg>`,
  };

  function osKey(platform, name) {
    const p = (str(platform) + " " + str(name)).toLowerCase();
    if (/iphone|ios|ipad|phone/.test(p)) return "phone";
    if (/android|pixel|galaxy/.test(p)) return "android";
    if (/win/.test(p)) return "windows";
    if (/mac|darwin|osx|apple/.test(p)) return "mac";
    if (/linux|ubuntu|debian|fedora|arch|wsl/.test(p)) return "linux";
    return "computer";
  }
  function osIcon(platform, name) {
    return el("span", { class: "os-icon", html: OS[osKey(platform, name)], title: str(platform) || null });
  }

  // Agent brand glyphs (coloured where the brand is a colour; currentColor where the mark is mono).
  const BRAND = {
    claude: `<svg viewBox="0 0 24 24" aria-hidden="true"><g stroke="#D97757" stroke-width="2.3" stroke-linecap="round"><path d="M12 2.8v18.4M2.8 12h18.4M5.5 5.5l13 13M18.5 5.5l-13 13M8.4 3.3l7.2 17.4M15.6 3.3L8.4 20.7"/></g></svg>`,
    codex: `<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M12 2.6c1.5 0 2.7.9 3.3 2.1 1.3-.3 2.8.1 3.7 1.2.9 1.1 1.1 2.5.6 3.8 1.1.7 1.8 1.9 1.8 3.3s-.7 2.6-1.8 3.3c.5 1.3.3 2.7-.6 3.8-.9 1.1-2.4 1.5-3.7 1.2-.6 1.2-1.8 2.1-3.3 2.1s-2.7-.9-3.3-2.1c-1.3.3-2.8-.1-3.7-1.2-.9-1.1-1.1-2.5-.6-3.8C1.7 15.6 1 14.4 1 13s.7-2.6 1.8-3.3c-.5-1.3-.3-2.7.6-3.8.9-1.1 2.4-1.5 3.7-1.2.6-1.2 1.8-2.1 3.3-2.1z" opacity=".95"/><path d="M8.3 10l2.6 2.6-2.6 2.6M12.6 15.6h3.6" stroke="var(--tint-hex, #1E1828)" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" fill="none"/></svg>`,
    openai: `<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"><path d="M12 3.2l7.6 4.4v8.8L12 20.8l-7.6-4.4V7.6z"/><path d="M12 3.2v8.8l7.6 4.4M12 12l-7.6 4.4"/></svg>`,
    gemini: `<svg viewBox="0 0 24 24" aria-hidden="true"><defs><linearGradient id="gm" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#4F8BFF"/><stop offset=".55" stop-color="#9B72FF"/><stop offset="1" stop-color="#F3A0C8"/></linearGradient></defs><path fill="url(#gm)" d="M12 2c.7 5.3 4.7 9.3 10 10-5.3.7-9.3 4.7-10 10-.7-5.3-4.7-9.3-10-10 5.3-.7 9.3-4.7 10-10z"/></svg>`,
    deepseek: `<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="#4D6BFE" d="M21.4 6.2c-.3-.1-.4.1-.6.3l-.2.2c-.6.6-1.3 1-2.2 1-1.3-.1-2.4.3-3.4 1.3-.2-1.2-.9-2-2-2.5-.6-.2-1.1-.5-1.5-1.1-.3-.4-.4-.8-.5-1.2 0-.3-.1-.5-.4-.6-.3 0-.4.2-.5.4-.5.9-.7 1.9-.7 2.9.1 2.2 1 4 2.7 5.2.2.1.3.3.2.5l-.4 1.1c-.1.3-.2.3-.5.2-1-.4-1.8-1-2.6-1.8-1.3-1.2-2.4-2.7-3.9-3.8l-1-.7c-1.5-1.4.2-2.6.6-2.7.4-.2.1-.7-1.2-.7S1.8 5 1.4 5.2C.8 5 .2 5 -.4 5.1L.1 6c.9 1.2 1.6 2.3 1.9 3.6.6 2.5 2.2 5 4.5 6.6 2.4 1.7 5.2 2.4 8.1 2 1.9-.3 3.6-1.1 5-2.4.5-.5 1-1 .9-1.7 0-.5-.4-.6-.8-.5-1 .3-2 .2-2.9-.3 1.6-.2 3-1 3.9-2.4.6-.9 1-1.9 1.2-3 .1-.6.2-1.2-.5-1.5z"/></svg>`,
    ollama: `<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><path d="M8 7.5V4.2c0-.9 1.4-.9 1.4 0v2.6M16 7.5V4.2c0-.9-1.4-.9-1.4 0v2.6"/><path d="M6.5 20v-6.2C6.5 10 8.8 7 12 7s5.5 3 5.5 6.8V20"/><circle cx="10" cy="12.6" r=".8" fill="currentColor"/><circle cx="14" cy="12.6" r=".8" fill="currentColor"/><path d="M11 15.4h2"/></svg>`,
    antigravity: `<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="#5B8CFF" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20c2.5-1 3.5-5 5-9.5C10 7.5 11 4 12 4s2 3.5 3 6.5c1.5 4.5 2.5 8.5 5 9.5"/></svg>`,
    other: `<svg viewBox="0 0 24 24" aria-hidden="true" fill="currentColor"><path d="M12 3.5l1.9 5.1 5.1 1.9-5.1 1.9L12 17.5l-1.9-5.1L5 10.5l5.1-1.9z" opacity=".85"/><circle cx="18.5" cy="18" r="1.6"/></svg>`,
  };
  function brandKey(agent) {
    const a = str(agent).toLowerCase();
    if (!a) return null;
    for (const k of ["claude", "codex", "gemini", "deepseek", "ollama", "antigravity"]) if (a.includes(k)) return k;
    if (/openai|gpt|chatgpt/.test(a)) return "openai";
    return "other";
  }
  function brandIcon(agent, small) {
    const k = brandKey(agent);
    if (!k) return null;
    return el("span", { class: "brand-icon" + (small ? " sm" : ""), html: BRAND[k], title: str(agent) });
  }

  // ═══════════════════════════════════════ Colour (port of MacThemeColour) ═══════════════════════════════════════

  const DEFAULT_HEX = "#E1FF42";
  const ACCENTS = [
    { id: "lime", name: "Neon", hex: "#E1FF42" },
    { id: "pink", name: "Pink", hex: "#FF4FB8" },
    { id: "magenta", name: "Magenta", hex: "#E040FB" },
    { id: "violet", name: "Violet", hex: "#A77BFF" },
    { id: "cyan", name: "Cyan", hex: "#38E1FF" },
    { id: "blue", name: "Blue", hex: "#4F8BFF" },
    { id: "emerald", name: "Emerald", hex: "#2EE59D" },
    { id: "amber", name: "Amber", hex: "#FFB23F" },
    { id: "coral", name: "Coral", hex: "#FF6B5E" },
  ];
  const ACCENT_ALIAS = { neon: "lime", yellow: "lime", default: "lime", green: "emerald", purple: "violet", lilac: "violet", orange: "amber", red: "coral", rose: "pink", teal: "cyan" };

  function normHex(v) {
    const s = str(v);
    if (/^#[0-9a-f]{6}$/i.test(s)) return s.toUpperCase();
    if (/^#[0-9a-f]{3}$/i.test(s)) return ("#" + s[1] + s[1] + s[2] + s[2] + s[3] + s[3]).toUpperCase();
    return null;
  }
  function accentHex(pref) {
    const hex = normHex(pref);
    if (hex) return hex;
    let id = str(pref).toLowerCase();
    id = ACCENT_ALIAS[id] || id;
    const found = ACCENTS.find((a) => a.id === id);
    return found ? found.hex : DEFAULT_HEX;
  }

  const rgb = (hex) => {
    const v = parseInt(hex.slice(1), 16);
    return [(v >> 16) / 255, ((v >> 8) & 255) / 255, (v & 255) / 255];
  };
  const hexOf = (c) => "#" + c.map((v) => Math.round(clamp01(v) * 255).toString(16).padStart(2, "0")).join("").toUpperCase();
  const lin = (v) => (v <= 0.04045 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4));
  const luminance = (c) => 0.2126 * lin(c[0]) + 0.7152 * lin(c[1]) + 0.0722 * lin(c[2]);
  const shade = (c, toward, amount) => c.map((v) => v + (toward - v) * amount);
  const rgbList = (hex) => rgb(hex).map((v) => Math.round(v * 255)).join(", ");

  /** Move toward black (0) or white (1) just far enough to reach a luminance limit. */
  function tone(hex, limit, toward) {
    const c = rgb(hex);
    const up = toward !== 0;
    if ((luminance(c) >= limit) === up) return hex;
    let low = 0, high = 1;
    for (let i = 0; i < 12; i++) {
      const mid = (low + high) / 2;
      if ((luminance(shade(c, toward, mid)) >= limit) === up) high = mid; else low = mid;
    }
    return hexOf(shade(c, toward, high));
  }
  const glowInk = (hex, dark) => (dark ? tone(hex, 0.91, 1) : tone(hex, 0.045, 0));
  const perimeter = (hex, dark) => (hex === DEFAULT_HEX ? hex : dark ? tone(hex, 0.26, 1) : tone(hex, 0.36, 0));
  function controls(hex, dark, ground) {
    let fill = hex;
    if (hex !== DEFAULT_HEX) fill = dark ? tone(hex, 0.16, 1) : tone(hex, 0.26, 0);
    const c = rgb(fill);
    const whiteInk = luminance(c) < 0.179;
    const pressed = hexOf(shade(c, whiteInk ? 0 : 1, 0.15));
    const g = rgb(ground);
    const wash = hexOf(g.map((v, i) => v + (c[i] - v) * 0.15));
    return {
      accent: fill, pressed, onAccent: whiteInk ? "#FFFFFF" : "#000000", ink: glowInk(hex, dark), wash,
      focus: dark ? tone(hex, 0.46, 1) : tone(hex, 0.21, 0),
    };
  }
  function waveform(hex, glass) {
    let primary, soften;
    if (glass === "clearGlass") { primary = tone(hex, 0.45, 1); soften = 0.5; }
    else if (glass === "frostedLight") { primary = tone(hex, 0.10, 0); soften = 0.25; }
    else { primary = tone(hex, 0.30, 1); soften = 0.4; }
    return { primary, secondary: hexOf(shade(rgb(primary), 1, soften)) };
  }

  // MacGlassTokens + MacPalette.
  const GLASS = {
    frostedDark: { tint: "#1E1828", ink: "#FBF7FF", muted: "#C9BED2", accent: "#D9BCFA", highlight: "#EEFF75", highlightInk: "#211B29", waveform: "#D9BCFA", active: "#6BE38B", needsYou: "#FF9D5C", hairlineInk: "#FFFFFF", hairlineOpacity: 0.16, specular: 0.22, defaultOpacity: 70, dark: true },
    frostedLight: { tint: "#FAF7FD", ink: "#211B29", muted: "#5E556A", accent: "#73459C", highlight: "#EEFF75", highlightInk: "#211B29", waveform: "#73459C", active: "#1D8A46", needsYou: "#B9500F", hairlineInk: "#211B29", hairlineOpacity: 0.12, specular: 0.55, defaultOpacity: 78, dark: false },
    clearGlass: { tint: "#14101C", ink: "#FBF7FF", muted: "#D6CDE0", accent: "#D9BCFA", highlight: "#EEFF75", highlightInk: "#211B29", waveform: "#EDE6F8", active: "#6BE38B", needsYou: "#FF9D5C", hairlineInk: "#FFFFFF", hairlineOpacity: 0.22, specular: 0.18, defaultOpacity: 12, dark: true },
  };
  const PALETTE = {
    dark: { paper: "#141217", card: "#211E26", secondary: "#C8BFCE", dim: "#ADA2B5", line: "#39333F", sheet: "#29242F", success: "#5FD6C7", successFill: "#15302D", warning: "#FFD48A", warningFill: "#433522", danger: "#FF6482", dangerFill: "#3A1922" },
    light: { paper: "#FCFAFD", card: "#F1EDF4", secondary: "#514859", dim: "#675D6F", line: "#DAD3DF", sheet: "#FFFDFF", success: "#0B7468", successFill: "#E2F4F1", warning: "#774909", warningFill: "#FBEFD6", danger: "#C81E4A", dangerFill: "#FBE7EC" },
  };
  // The bridge stores theme as "system" | "light" | "dark" (tray.json "appearance"). Mac's Clear Glass is the dark
  // glass at a very low Backdrop opacity, so it is saved as dark + opacity 12 and read back the same way.
  const THEMES = [
    { id: "dark", glass: "frostedDark", name: "Frosted Dark", save: { theme: "dark", opacity: 70 } },
    { id: "light", glass: "frostedLight", name: "Frosted Light", save: { theme: "light", opacity: 78 } },
    { id: "clear", glass: "clearGlass", name: "Clear Glass", save: { theme: "dark", opacity: 12 } },
  ];
  const CLEAR_MAX = 20;
  const LIGHT_QUERY = window.matchMedia ? window.matchMedia("(prefers-color-scheme: light)") : { matches: false };
  function glassThemeOf(t, opacity) {
    const v = str(t).toLowerCase();
    if (v.includes("clear")) return "clearGlass";
    const light = v.includes("light") || ((v === "system" || v === "auto" || !v) && LIGHT_QUERY.matches);
    if (light) return "frostedLight";
    return typeof opacity === "number" && opacity <= CLEAR_MAX ? "clearGlass" : "frostedDark";
  }

  // ═══════════════════════════════════════ State ═══════════════════════════════════════

  let S = {
    connected: false, status_text: "", you: "", speaker: "", devices: [], muted: false,
    speaking: { active: false }, captions: [], home_inbox: { pinned: [], working: [], needs_you: [] },
    attention_count: 0, health: {}, prefs: {}, sound_mix: {}, voices: [], update: {}, portrait_data_uri: "",
  };
  const ui = {
    stack: [{ page: "home" }],
    mode: "expanded",
    pinned: false,
    hovering: false,
    focused: document.hasFocus(),
    lockUntil: 0,
    lastSize: { w: 340, h: 560 },
    popover: false,
    thread: null,
    threadData: null,
    threadsCache: null,
    attention: null,
  };
  /** Derived theme values the canvases need every frame. */
  const T = {
    glass: "frostedDark", dark: true, hex: DEFAULT_HEX, accentOn: true,
    waveP: [217, 188, 250], waveS: [237, 228, 248], perim: [225, 255, 66],
  };
  let themeKey = "";

  // ═══════════════════════════════════════ Bridge ═══════════════════════════════════════

  const bridge = {
    api() { return window.pywebview && window.pywebview.api; },
    has(name) { const a = this.api(); return !!(a && typeof a[name] === "function"); },
    async call(name, ...args) {
      const a = this.api();
      if (!a || typeof a[name] !== "function") return DEMO ? demo.call(name, args) : undefined;
      try {
        return await a[name](...args);
      } catch (e) {
        console.warn("[hearwire] " + name + " failed:", e);
        return undefined;
      }
    },
    async strict(name, ...args) {
      const a = this.api();
      if (!a || typeof a[name] !== "function") {
        if (DEMO) return demo.call(name, args);
        throw new Error("Hearwire isn’t ready yet.");
      }
      return a[name](...args);
    },
  };

  function parse(payload) {
    if (typeof payload === "string") {
      try { return JSON.parse(payload); } catch (_) { return payload; }
    }
    return payload;
  }

  window.__hwPush = function (type, payload) {
    try {
      const p = parse(payload) || {};
      if (type === "meter") onMeter(p);
      else if (type === "state") applyState(p);
      else if (type === "update") onUpdate(p);
      else if (type === "hover") setHover(p === true || !!(p && p.hover));
      else if (type === "focus") { ui.focused = p === true || !!(p && p.focused); applyBackdrop(); }
      else if (type === "attention") { ui.attention = p; if (page() === "needs") renderNeeds(); }
    } catch (e) {
      console.warn("[hearwire] push failed:", type, e);
    }
  };

  // ═══════════════════════════════════════ Theme application ═══════════════════════════════════════

  function prefs() { return S.prefs || {}; }

  function opacityFraction(p) {
    const v = p.opacity;
    if (typeof v !== "number" || !isFinite(v)) return GLASS[glassThemeOf(p.theme)].defaultOpacity / 100;
    return clamp01(v / 100);
  }
  const isSolid = (p) => p.glass === "none" || p.glass === false;

  function applyTheme(force) {
    const p = prefs();
    const key = JSON.stringify([p.theme, p.accent, p.opacity, p.glass]);
    if (key === themeKey && !force) { applyBackdrop(); return; }
    themeKey = key;
    const glassId = glassThemeOf(p.theme, p.opacity);
    const g = GLASS[glassId];
    const pal = PALETTE[g.dark ? "dark" : "light"];
    const accentPref = str(p.accent).toLowerCase();
    const accentOn = !(accentPref === "off" || accentPref === "none" || p.accent === false);
    const hex = accentHex(p.accent);
    const ctl = controls(hex, g.dark, g.dark ? "#211E26" : "#F1EDF4");
    const wave = accentOn ? waveform(hex, glassId) : { primary: g.waveform, secondary: g.waveform };
    const perim = perimeter(hex, g.dark);
    const root = document.documentElement;
    const set = (k, v) => root.style.setProperty(k, v);

    root.dataset.scheme = g.dark ? "dark" : "light";
    if (accentOn) root.removeAttribute("data-no-accent"); else root.setAttribute("data-no-accent", "");
    set("--tint-rgb", rgbList(g.tint));
    set("--tint-hex", g.tint);
    set("--ink", g.ink);
    set("--ink-rgb", rgbList(g.ink));
    set("--muted", g.muted);
    set("--glass-accent", g.accent);
    set("--highlight", accentOn ? ctl.accent : g.highlight);
    set("--highlight-ink", accentOn ? ctl.onAccent : g.highlightInk);
    set("--active", g.active);
    set("--needs", g.needsYou);
    set("--hairline", `rgba(${rgbList(g.hairlineInk)}, ${g.hairlineOpacity})`);
    set("--specular", String(g.specular));
    set("--paper", pal.paper);
    set("--paper-rgb", rgbList(pal.paper));
    set("--card", pal.card);
    set("--secondary", pal.secondary);
    set("--dim", pal.dim);
    set("--line", pal.line);
    set("--sheet", pal.sheet);
    set("--success", pal.success);
    set("--success-fill", pal.successFill);
    set("--warning", pal.warning);
    set("--warning-fill", pal.warningFill);
    set("--danger", pal.danger);
    set("--danger-fill", pal.dangerFill);
    set("--accent", accentOn ? ctl.accent : g.ink);
    set("--accent-pressed", accentOn ? ctl.pressed : g.muted);
    set("--on-accent", accentOn ? ctl.onAccent : g.tint);
    set("--accent-ink", accentOn ? ctl.ink : g.ink);
    set("--accent-wash", accentOn ? ctl.wash : pal.card);
    set("--accent-rgb", rgbList(accentOn ? hex : g.accent));
    set("--perimeter-rgb", rgbList(perim));
    set("--focus", ctl.focus);

    T.glass = glassId; T.dark = g.dark; T.hex = hex; T.accentOn = accentOn;
    T.waveP = rgb(wave.primary).map((v) => Math.round(v * 255));
    T.waveS = rgb(wave.secondary).map((v) => Math.round(v * 255));
    T.perim = rgb(perim).map((v) => Math.round(v * 255));
    applyBackdrop();
    meter.dirty = true;
  }

  /** MacGlassLevel: focus-aware scrim + frost; solid when glass is off. */
  function applyBackdrop() {
    const p = prefs();
    const panel = $("#panel");
    const solid = isSolid(p);
    const root = document.documentElement;
    if (solid) {
      panel.setAttribute("data-solid", "");
      root.style.setProperty("--scrim", "1");
      root.style.setProperty("--text-shadow", "none");
      return;
    }
    panel.removeAttribute("data-solid");
    const o = opacityFraction(p);
    const focused = ui.focused || ui.hovering;
    const scrim = o >= 1 ? 1 : focused ? Math.min(1, 0.24 + 0.76 * o) : 0.04 + 0.42 * o;
    const frost = focused ? 0.48 + 0.42 * o : 0.14 + 0.24 * o;
    root.style.setProperty("--scrim", scrim.toFixed(3));
    root.style.setProperty("--frost", Math.round(12 + 14 * frost) + "px");
    const shadow = scrim < 0.4 ? 0.55 * (1 - scrim / 0.4) : 0;
    root.style.setProperty("--text-shadow", shadow > 0
      ? `0 0 1.6px rgba(var(--paper-rgb), ${shadow.toFixed(2)}), 0 0 4px rgba(var(--paper-rgb), ${(shadow * 0.6).toFixed(2)})`
      : "none");
  }

  // ═══════════════════════════════════════ State application ═══════════════════════════════════════

  function applyState(next) {
    if (!next || typeof next !== "object") return;
    const prevPortrait = S.portrait_data_uri;
    S = Object.assign({}, S, next);
    if (next.prefs) S.prefs = Object.assign({}, next.prefs);
    S.speaking = Object.assign({ active: false }, S.speaking || {});
    if (!Array.isArray(S.devices)) S.devices = [];
    if (!Array.isArray(S.captions)) S.captions = [];

    const p = prefs();
    const locked = performance.now() < ui.lockUntil;
    if (!locked) {
      if (typeof p.pinned === "boolean") setPinned(p.pinned, false);
      if (typeof p.compact === "boolean") setMode(p.compact ? "strip" : "expanded", false);
    }
    applyTheme();
    if (S.portrait_data_uri !== prevPortrait) renderPortrait();
    if ("speaking" in next) meter.active = !!S.speaking.active;
    renderAll();
  }

  function onUpdate(u) {
    S.update = Object.assign({}, S.update || {}, u || {});
    renderNavBadges();
    if (page() === "settings") renderUpdateSection();
  }

  // ═══════════════════════════════════════ Layout state: pin / compact / pages ═══════════════════════════════════════

  function setPinned(pinned, local) {
    if (pinned === ui.pinned && !local) return;
    ui.pinned = pinned;
    $("#panel").classList.toggle("pinned", pinned);
    for (const id of ["#btn-pin", "#strip-pin"]) {
      const b = $(id);
      b.innerHTML = pinned ? ICON.pinned : ICON.pin;
      b.setAttribute("aria-pressed", String(pinned));
      b.title = pinned ? "Unpin" : "Pin";
      b.setAttribute("aria-label", pinned ? "Unpin" : "Pin");
    }
    if (pinned) {
      closePopover();
      if (ui.stack.length > 1) { ui.stack = [{ page: "home" }]; showPage(); }
    }
    renderHeader();
    scheduleHotspots();
  }

  function setMode(mode, local) {
    if (mode === ui.mode) return;
    ui.mode = mode;
    $("#panel").dataset.mode = mode;
    if (mode === "strip") closePopover();
    resizeCanvases();
    renderStrip();
    scheduleHotspots();
    if (local) setTimeout(scheduleHotspots, 320);
  }

  function togglePin() {
    const next = !ui.pinned;
    ui.lockUntil = performance.now() + 1500;
    S.prefs = Object.assign({}, S.prefs, { pinned: next });
    setPinned(next, true);
    bridge.call("save_prefs", { pinned: next });
  }

  function collapse() {
    if (ui.mode === "strip") return;
    ui.lastSize = { w: Math.max(300, window.innerWidth || 340), h: Math.max(240, window.innerHeight || 560) };
    ui.lockUntil = performance.now() + 1500;
    S.prefs = Object.assign({}, S.prefs, { compact: true });
    setMode("strip", true);
    bridge.call("save_prefs", { compact: true });
    bridge.call("resize_window", 340, 56);
  }

  function expand() {
    if (ui.mode === "expanded") return;
    ui.lockUntil = performance.now() + 1500;
    S.prefs = Object.assign({}, S.prefs, { compact: false });
    setMode("expanded", true);
    bridge.call("save_prefs", { compact: false });
    bridge.call("resize_window", ui.lastSize.w || 340, ui.lastSize.h || 560);
  }

  const PAGE_TITLES = { home: "Hearwire", threads: "Threads", thread: "Thread", needs: "Needs attention", health: "Health", settings: "Settings" };
  const page = () => ui.stack[ui.stack.length - 1].page;

  function push(name, data) {
    if (ui.pinned) return;
    closePopover();
    ui.stack.push({ page: name, data: data || null });
    showPage();
  }
  function back() {
    if (ui.stack.length <= 1) return;
    ui.stack.pop();
    showPage();
  }
  function goHome() {
    ui.stack = [{ page: "home" }];
    showPage();
  }

  function showPage() {
    const current = ui.stack[ui.stack.length - 1];
    for (const sec of document.querySelectorAll(".page")) {
      const on = sec.dataset.page === current.page;
      if (on && sec.hidden) {
        sec.hidden = false;
        sec.style.animation = "none";
        void sec.offsetWidth; // restart the opacity-only fade (MacFadeIn)
        sec.style.animation = "";
      } else if (!on) {
        sec.hidden = true;
      }
    }
    renderHeader();
    if (current.page === "threads") loadThreads();
    else if (current.page === "thread") loadThread(current.data);
    else if (current.page === "needs") loadNeeds();
    else if (current.page === "health") renderHealth();
    else if (current.page === "settings") renderSettings();
    resizeCanvases();
    scheduleHotspots();
  }

  // ═══════════════════════════════════════ Rendering: header ═══════════════════════════════════════

  function renderHeader() {
    const pg = page();
    const pinnedHUD = ui.pinned;
    const showBack = ui.stack.length > 1 && !pinnedHUD;
    const back = $("#btn-back");
    back.hidden = !showBack;
    $("#header").classList.toggle("has-back", showBack);
    let title = PAGE_TITLES[pg] || "Hearwire";
    if (pg === "thread" && ui.thread) title = ui.thread.title || "Thread";
    $("#header-title").textContent = title;
    $("#header-line").classList.toggle("off", pg === "home");
    const home = pg === "home";
    $("#btn-pin").hidden = !(home || pinnedHUD);
    $("#btn-compact").hidden = !home;
    $("#btn-close").hidden = !home;
    const conn = $("#btn-conn");
    const showConn = home && !pinnedHUD && S.connected === false;
    conn.hidden = !showConn;
    if (showConn) {
      conn.innerHTML = ICON.wifiOff;
      conn.appendChild(document.createTextNode(str(S.status_text) && str(S.status_text).length < 22 ? str(S.status_text) : "Offline"));
      conn.classList.add("bad");
    }
  }

  // ═══════════════════════════════════════ Rendering: home ═══════════════════════════════════════

  function renderPortrait() {
    const uri = str(S.portrait_data_uri);
    for (const [imgSel, fallbackSel] of [["#portrait-img", "#portrait-fallback"], ["#strip-img", null]]) {
      const img = $(imgSel);
      if (uri) {
        if (img.getAttribute("src") !== uri) img.src = uri;
        img.hidden = false;
        if (fallbackSel) $(fallbackSel).style.display = "none";
      } else {
        img.hidden = true;
        img.removeAttribute("src");
        if (fallbackSel) $(fallbackSel).style.display = "";
      }
    }
    const face = $("#strip-face");
    if (!uri && !face.querySelector("svg.portrait-fallback")) {
      const clone = $("#portrait-fallback").cloneNode(true);
      clone.removeAttribute("id");
      clone.style.display = "";
      face.insertBefore(clone, face.firstChild);
    } else if (uri) {
      const svg = face.querySelector("svg.portrait-fallback");
      if (svg) svg.remove();
    }
  }

  function speakerDevice() {
    const ds = S.devices || [];
    return ds.find((d) => d && d.active) || ds.find((d) => d && d.id === S.speaker) || null;
  }

  /** MacHeadingText: label, tone, title and detail for the hero and the strip. */
  function heading() {
    const sp = S.speaking || {};
    const speaking = !!(sp.active || meter.active);
    let tone = "normal";
    let label;
    if (S.connected === false) { tone = "problem"; label = "Not connected"; }
    else if (speaking) { tone = "speaking"; label = str(sp.status_label) || "Now speaking"; }
    else if (S.muted) { tone = "muted"; label = "Muted"; }
    else label = str(sp.status_label) || (str(sp.title) ? "Last routed" : str(S.status_text) || "Last routed");
    if (speaking && /^speaking$/i.test(label)) label = "Now speaking";
    const title = str(sp.title);
    const dev = speakerDevice();
    const detail = tone === "problem"
      ? str(S.status_text) || "Hearwire can’t reach your hub."
      : [str(sp.voice_name), dev ? str(dev.name) : ""].filter(Boolean).join(" · ");
    return { tone, label, title, detail, agent: str(sp.agent), platform: str(sp.platform), speaking };
  }

  let lastHeroKey = "";
  function renderHero() {
    const h = heading();
    const key = JSON.stringify([h, S.muted]);
    if (key === lastHeroKey) return;
    lastHeroKey = key;
    const label = $("#status-label");
    label.className = "status-label" + (h.tone === "speaking" ? " speaking" : h.tone === "problem" ? " problem" : "");
    const icon = $("#status-icon");
    if (h.tone === "muted") { icon.hidden = false; icon.innerHTML = ICON.speakerSlash; }
    else if (h.tone === "problem") { icon.hidden = false; icon.innerHTML = ICON.warn; }
    else { icon.hidden = true; icon.innerHTML = ""; }
    $("#status-text").textContent = h.label;
    const title = $("#hero-title");
    title.textContent = h.title || " ";
    title.title = h.title;

    const icons = $("#hero-icons");
    icons.textContent = "";
    const brand = h.tone !== "problem" ? brandIcon(h.agent) : null;
    const os = h.tone !== "problem" && h.platform ? osIcon(h.platform) : null;
    if (brand) icons.appendChild(brand);
    if (brand && os) icons.appendChild(el("span", { class: "sep" }));
    if (os) icons.appendChild(os);
    if (!brand && !os && h.detail) icons.appendChild(el("span", { class: "detail", text: h.detail, title: h.detail }));
    icons.title = [h.agent, h.platform].filter(Boolean).join(" · ");

    $("#portrait").title = h.title ? `${h.label} · ${h.title}` : "Bella";
    renderMuteButtons();
  }

  function renderMuteButtons() {
    const muted = !!S.muted;
    for (const id of ["#btn-mute", "#strip-mute"]) {
      const b = $(id);
      b.innerHTML = muted ? ICON.speakerSlash : ICON.speaker;
      b.setAttribute("aria-pressed", String(muted));
      b.title = muted ? "Unmute" : "Mute";
      b.setAttribute("aria-label", muted ? "Unmute" : "Mute");
      b.disabled = S.connected === false && !muted;
    }
    for (const id of ["#btn-skip", "#strip-skip"]) {
      const b = $(id);
      b.disabled = S.connected === false;
    }
  }

  let lastCaptionKey = "";
  function renderCaptions() {
    const list = (S.captions || []).map(str).filter(Boolean).slice(-6);
    const key = list.join("\u0001") + "|" + (meter.active ? 1 : 0);
    if (key === lastCaptionKey) return;
    lastCaptionKey = key;
    const inner = $("#captions-inner");
    const existing = Array.from(inner.children).filter((n) => n.classList.contains("cap"));
    if (!list.length) {
      inner.textContent = "";
      return;
    }
    // Reuse lines that are unchanged so only new lines animate in (MacCaptionArea insertion transition).
    const keep = [];
    for (let i = 0; i < list.length; i++) {
      const prev = existing.find((n) => n.dataset.text === list[i] && !keep.includes(n));
      keep.push(prev || null);
    }
    inner.textContent = "";
    list.forEach((text, i) => {
      const node = keep[i] || el("div", { class: "cap" });
      node.dataset.text = text;
      node.textContent = text;
      node.classList.toggle("current", i === list.length - 1);
      inner.appendChild(node);
    });
  }

  function inboxRows(kind) {
    const box = S.home_inbox || {};
    const rows = Array.isArray(box[kind]) ? box[kind] : [];
    return rows.filter(Boolean).map((r) => (typeof r === "string" ? { title: r } : r));
  }

  let lastInboxKey = "";
  function renderInbox() {
    const box = $("#inbox");
    const sections = [
      { kind: "pinned", title: "Pinned & active" },
      { kind: "working", title: "Working" },
      { kind: "needs_you", title: "Needs you" },
    ].map((s) => Object.assign(s, { rows: inboxRows(s.kind) })).filter((s) => s.rows.length);
    const key = JSON.stringify(sections.map((s) => s.rows.map((r) => [r.title, r.status, r.status_label, r.agent, r.thread_id, r.id])));
    if (key === lastInboxKey && !box.hidden === !!sections.length) return;
    lastInboxKey = key;
    box.textContent = "";
    box.hidden = !sections.length;
    let budget = 6;
    for (const s of sections) {
      if (budget <= 0) break;
      const sec = el("div", { class: "inbox-section" }, el("div", { class: "inbox-head", role: "heading", "aria-level": "3", text: s.title }));
      for (const r of s.rows.slice(0, Math.min(3, budget))) {
        budget--;
        const title = str(r.title) || str(r.thread_title) || str(r.name) || "Untitled thread";
        const status = str(r.status_label) || str(r.status_text) || statusWord(r.status)
          || (s.kind === "needs_you" ? "Needs you" : s.kind === "working" ? "Working" : "Active");
        sec.appendChild(el("button", {
          class: "row-btn", type: "button", title: `${title} — opens the thread`,
          onclick: () => openThread(r),
        },
          brandIcon(r.agent || r.model, true) || el("span", { class: "brand-icon sm", html: BRAND.other }),
          el("span", { class: "row-title", text: title }),
          el("span", { class: "row-status" + (s.kind === "needs_you" ? " needs" : ""), text: status })));
      }
      box.appendChild(sec);
    }
    resizeCanvases();
    scheduleHotspots();
  }

  function renderSpeakerPill() {
    const dev = speakerDevice();
    const name = dev ? str(dev.name) || str(dev.id) : str(S.speaker) || "No speaker";
    $("#speaker-name").textContent = name;
    const os = $("#speaker-os");
    os.innerHTML = OS[osKey(dev && dev.platform, dev && dev.name)];
    $("#speaker-chev").innerHTML = ICON.chevUp;
    $("#speaker-pill").title = `Bella speaks on ${name}. Choose another speaker.`;
    if (ui.popover) renderPopover();
  }

  function renderNavBadges() {
    const n = num(S.attention_count, 0);
    const needs = $("#nav-needs");
    needs.innerHTML = n > 0 ? ICON.bellBadge : ICON.bell;
    needs.classList.toggle("attn", n > 0);
    if (n > 0) needs.appendChild(el("span", { class: "badge-dot", "aria-hidden": "true" }));
    const label = n > 0 ? `Needs attention (${n})` : "Needs attention";
    needs.title = label;
    needs.setAttribute("aria-label", label);
    const settings = $("#nav-settings");
    settings.innerHTML = ICON.gear;
    if (updateInfo().available) settings.appendChild(el("span", { class: "badge-dot update", "aria-hidden": "true" }));
  }

  // Speaker popover (MacSpeakerPickerPopup).
  function renderPopover() {
    const pop = $("#speaker-pop");
    pop.textContent = "";
    pop.appendChild(el("div", { class: "pop-head", text: "Bella speaks on" }));
    const devices = S.devices || [];
    if (!devices.length) pop.appendChild(el("div", { class: "pop-item", text: "No speakers yet", disabled: true }));
    const current = speakerDevice();
    for (const d of devices) {
      if (!d) continue;
      const active = current ? current.id === d.id : false;
      const online = d.online !== false;
      const item = el("button", {
        class: "pop-item", type: "button", role: "menuitemradio", "aria-checked": String(active),
        onclick: () => chooseSpeaker(d),
      },
        el("span", { class: "dot " + (online ? "on" : "off") }),
        osIcon(d.platform, d.name),
        el("span", { class: "name", text: str(d.name) || str(d.id) }),
        !online ? el("span", { class: "state", text: "Offline" }) : null,
        active ? el("span", { class: "check", html: ICON.check }) : null);
      pop.appendChild(item);
    }
  }
  function openPopover() {
    if (ui.pinned || S.connected === false && !(S.devices || []).length) return;
    ui.popover = true;
    renderPopover();
    $("#speaker-pop").hidden = false;
    $("#speaker-catch").hidden = false;
    $("#speaker-pill").setAttribute("aria-expanded", "true");
    const first = $("#speaker-pop .pop-item[aria-checked='true']") || $("#speaker-pop .pop-item");
    if (first && first.focus) first.focus({ preventScroll: true });
  }
  function closePopover() {
    if (!ui.popover) return;
    ui.popover = false;
    $("#speaker-pop").hidden = true;
    $("#speaker-catch").hidden = true;
    $("#speaker-pill").setAttribute("aria-expanded", "false");
  }
  async function chooseSpeaker(d) {
    closePopover();
    if (!d || d.id == null) return;
    S.speaker = d.id;
    S.devices = (S.devices || []).map((x) => Object.assign({}, x, { active: x.id === d.id }));
    renderSpeakerPill();
    renderHero();
    const r = await bridge.call("set_speaker", d.id);
    if (r && typeof r === "object" && !Array.isArray(r) && ("devices" in r || "speaker" in r)) applyState(r);
  }

  // Compact strip (MacStripContent).
  let lastStripKey = "";
  function renderStrip() {
    const h = heading();
    const key = JSON.stringify([h, ui.mode]);
    if (key === lastStripKey) return;
    lastStripKey = key;
    $("#strip-title").textContent = h.title || h.label || "Hearwire";
    $("#strip-middle").title = h.detail ? `${h.title || h.label} · ${h.detail}` : (h.title || h.label);
    const dot = $("#strip-dot");
    dot.hidden = h.tone === "muted" || h.tone === "problem";
    dot.classList.toggle("speaking", h.tone === "speaking");
    const brand = $("#strip-brand");
    const k = h.tone !== "problem" ? brandKey(h.agent) : null;
    brand.hidden = !k;
    if (k) brand.innerHTML = BRAND[k];
  }

  function renderAll() {
    renderHeader();
    renderHero();
    renderCaptions();
    renderInbox();
    renderSpeakerPill();
    renderNavBadges();
    renderStrip();
    const pg = page();
    if (pg === "health") renderHealth();
    if (pg === "settings") refreshSettingsValues();
    scheduleHotspots();
  }

  // ═══════════════════════════════════════ Pages: Threads ═══════════════════════════════════════

  function asList(r, ...keys) {
    if (Array.isArray(r)) return r;
    if (r && typeof r === "object") for (const k of keys) if (Array.isArray(r[k])) return r[k];
    return [];
  }
  const threadId = (r) => str(r && (r.thread_id != null ? r.thread_id : r.thread != null ? r.thread : r.id));
  const threadOrigin = (r) => str(r && (r.origin != null ? r.origin : r.machine != null ? r.machine : ""));

  async function loadThreads() {
    const box = $("#threads-list");
    if (!ui.threadsCache) box.replaceChildren(el("div", { class: "empty", text: "Loading threads…" }));
    else renderThreads(ui.threadsCache);
    const r = await bridge.call("get_threads");
    if (page() !== "threads") return;
    ui.threadsCache = asList(r, "threads", "items", "sessions", "rows");
    renderThreads(ui.threadsCache);
  }

  function renderThreads(rows) {
    const box = $("#threads-list");
    box.textContent = "";
    if (!rows.length) {
      box.appendChild(el("div", { class: "empty", html: ICON.threads },
        el("div", { text: "No threads yet." }),
        el("div", { class: "small", text: "Threads appear when an agent on a paired machine starts talking." })));
      return;
    }
    for (const r of rows) {
      if (!r) continue;
      const title = str(r.title) || str(r.name) || str(r.project) || "Untitled thread";
      const status = str(r.status_label) || str(r.status_text) || statusWord(r.status) || (r.pinned ? "Pinned" : "");
      const machine = str(r.machine_name) || str(r.machine) || str(r.device) || threadOrigin(r);
      const needs = /need|wait|approv/i.test(status);
      box.appendChild(el("button", { class: "thread-row", type: "button", onclick: () => openThread(r) },
        brandIcon(r.agent || r.model) || el("span", { class: "brand-icon", html: BRAND.other }),
        el("span", { class: "body" },
          el("span", { class: "t", text: title, title }),
          el("span", { class: "s" },
            r.platform ? osIcon(r.platform) : null,
            el("span", { text: [str(r.agent), machine].filter(Boolean).join(" · ") }))),
        status ? el("span", { class: "row-status" + (needs ? " needs" : ""), text: status }) : null,
        el("span", { class: "when", text: relTime(r.at || r.updated || r.updated_at || r.last_activity || r.ts || r.time) })));
    }
  }

  function openThread(row) {
    if (!row) return;
    const t = {
      origin: threadOrigin(row), id: threadId(row),
      title: str(row.title) || str(row.thread_title) || str(row.name) || "Thread", agent: str(row.agent),
    };
    if (!t.id) return;
    ui.thread = t;
    ui.threadData = null;
    if (page() === "thread") { ui.stack[ui.stack.length - 1].data = t; showPage(); }
    else push("thread", t);
  }

  async function loadThread(t) {
    t = t || ui.thread;
    if (!t) return goHome();
    ui.thread = t;
    renderHeader();
    const body = $("#thread-body");
    body.replaceChildren(el("div", { class: "empty", text: "Loading…" }));
    const r = await bridge.call("get_thread", t.origin, t.id);
    if (page() !== "thread" || ui.thread !== t) return;
    ui.threadData = r || {};
    const session = r && typeof r.session === "object" && r.session ? r.session : {};
    const title = str(r && r.title) || str(session.title) || str(session.name);
    if (title) { t.title = title; renderHeader(); }
    if (!t.agent && session.agent) t.agent = str(session.agent);
    renderThread();
  }

  function renderThread(extraNotice) {
    const t = ui.thread;
    const r = ui.threadData || {};
    const body = $("#thread-body");
    body.textContent = "";
    if (extraNotice) body.appendChild(el("div", { class: "notice " + (extraNotice.ok ? "ok" : "bad"), text: extraNotice.text }));
    if (r.error) body.appendChild(el("div", { class: "notice bad", text: str(r.error) }));
    const msgs = asList(r, "messages", "transcript", "items", "lines", "events");
    const wrap = el("div", { class: "transcript" });
    if (!msgs.length) wrap.appendChild(el("div", { class: "empty", text: "Nothing in this thread yet." }));
    for (const m of msgs) {
      if (!m) continue;
      const text = typeof m === "string" ? m : str(m.text != null ? m.text : m.content != null ? m.content : m.body != null ? m.body : m.message);
      if (!text) continue;
      const role = typeof m === "string" ? "agent" : str(m.role || m.kind || m.author || m.from).toLowerCase();
      const isUser = /^(user|you|human|owner|me|reply|person)$/.test(role);
      const who = isUser ? "You" : str(m.agent) || (t && t.agent) || (role && role !== "assistant" ? prettyKey(role) : "Agent");
      wrap.appendChild(el("div", { class: "msg " + (isUser ? "user" : "agent") },
        el("div", { class: "who" }, !isUser ? brandIcon(m.agent || (t && t.agent), true) : null, who,
          el("span", { class: "muted", text: relTime(m.ts || m.time || m.created_at) ? " · " + relTime(m.ts || m.time || m.created_at) : "" })),
        el("div", { class: "bubble", text })));
    }
    body.appendChild(wrap);
    requestAnimationFrame(() => { body.scrollTop = body.scrollHeight; });
  }

  async function sendReply(ev) {
    if (ev) ev.preventDefault();
    const input = $("#reply");
    const text = input.value.trim();
    const t = ui.thread;
    if (!text || !t) return;
    const btn = $("#send");
    btn.disabled = true;
    input.disabled = true;
    let ok = false, err = "";
    try {
      const r = await bridge.strict("send_reply", t.origin, t.id, text);
      ok = r !== false && !(r && (r.ok === false || r.error));
      if (!ok) err = str(r && r.error) || "Couldn’t send the reply.";
    } catch (e) {
      err = str(e && e.message) || "Couldn’t send the reply.";
    }
    input.disabled = false;
    if (ok) {
      input.value = "";
      autoGrow();
      const data = ui.threadData || (ui.threadData = {});
      const list = asList(data, "messages", "transcript", "items", "lines", "events");
      if (!Array.isArray(data.messages)) data.messages = list;
      data.messages.push({ role: "user", text, ts: Date.now() });
      renderThread();
    } else {
      renderThread({ ok: false, text: err });
    }
    btn.disabled = !input.value.trim();
    input.focus();
  }

  function autoGrow() {
    const input = $("#reply");
    input.style.height = "auto";
    input.style.height = Math.min(110, input.scrollHeight + 2) + "px";
    $("#send").disabled = !input.value.trim();
  }

  // ═══════════════════════════════════════ Pages: Needs attention ═══════════════════════════════════════

  async function loadNeeds() {
    const box = $("#needs-body");
    if (!ui.attention) box.replaceChildren(el("div", { class: "empty", text: "Loading…" }));
    else renderNeeds();
    const r = await bridge.call("get_attention");
    if (page() !== "needs") return;
    ui.attention = r || {};
    renderNeeds();
  }

  function renderNeeds(notice) {
    const box = $("#needs-body");
    const r = ui.attention || {};
    const approvals = asList(r, "approvals", "pending", "items");
    const waiting = Array.isArray(r) ? [] : asList(r, "needs_you", "threads", "questions");
    box.textContent = "";
    if (notice) box.appendChild(el("div", { class: "notice " + (notice.ok ? "ok" : "bad"), text: notice.text }));
    if (!approvals.length && !waiting.length) {
      box.appendChild(el("div", { class: "empty", html: ICON.shield },
        el("div", { text: "Nothing needs you right now." }),
        el("div", { class: "small", text: "Approvals and questions from your agents show up here." })));
      return;
    }
    if (approvals.length) {
      const sec = el("div", { class: "section" }, el("div", { class: "section-title", text: approvals.length === 1 ? "1 approval waiting" : `${approvals.length} approvals waiting` }));
      for (const a of approvals) {
        if (!a) continue;
        const id = str(a.id != null ? a.id : a.approval_id);
        const title = str(a.title) || str(a.summary) || (str(a.tool) ? "Allow " + str(a.tool) + "?" : "Approval");
        const detail = [str(a.command) || str(a.detail) || str(a.text) || str(a.body) || str(a.input), str(a.path), str(a.description)]
          .filter(Boolean).filter((v, i, all) => all.indexOf(v) === i).join("\n");
        const meta = [str(a.agent), str(a.tool) && str(a.title) ? str(a.tool) : "", str(a.thread_title) || str(a.project),
          str(a.device) || str(a.machine) || str(a.origin)].filter(Boolean);
        const card = el("div", { class: "approval" },
          el("div", { class: "t" }, brandIcon(a.agent), el("span", { text: title })),
          meta.length ? el("div", { class: "meta", text: meta.join(" · ") }) : null,
          detail ? el("pre", { text: detail }) : null);
        const actions = el("div", { class: "actions" });
        const deny = el("button", { class: "btn danger", type: "button", text: "Deny" });
        const approve = el("button", { class: "btn primary", type: "button", text: "Approve" });
        const decide = async (decision) => {
          deny.disabled = approve.disabled = true;
          let ok = false, err = "";
          try {
            const res = await bridge.strict("decide_approval", id, decision);
            ok = res !== false && !(res && (res.ok === false || res.error));
            if (!ok) err = str(res && res.error);
          } catch (e) { err = str(e && e.message); }
          if (ok) {
            card.style.transition = "opacity 220ms";
            card.style.opacity = "0";
            const list = asList(ui.attention, "approvals", "pending", "items");
            const idx = list.indexOf(a);
            if (idx >= 0) list.splice(idx, 1);
            S.attention_count = Math.max(0, num(S.attention_count, 1) - 1);
            renderNavBadges();
            setTimeout(() => { renderNeeds({ ok: true, text: decision === "approve" ? "Approved." : "Denied." }); loadNeeds(); }, 230);
          } else {
            deny.disabled = approve.disabled = false;
            renderNeeds({ ok: false, text: err || "Couldn’t send your decision. Try again." });
          }
        };
        deny.addEventListener("click", () => decide("deny"));
        approve.addEventListener("click", () => decide("approve"));
        actions.append(deny, approve);
        card.appendChild(actions);
        sec.appendChild(card);
      }
      box.appendChild(sec);
    }
    if (waiting.length) {
      const sec = el("div", { class: "section" }, el("div", { class: "section-title", text: "Waiting on you" }));
      for (const w of waiting) {
        if (!w) continue;
        const title = str(w.title) || str(w.name) || "Thread";
        sec.appendChild(el("button", { class: "thread-row", type: "button", onclick: () => openThread(w) },
          brandIcon(w.agent) || el("span", { class: "brand-icon", html: BRAND.other }),
          el("span", { class: "body" }, el("span", { class: "t", text: title }),
            el("span", { class: "s", text: str(w.status_text) || str(w.status_label) || statusWord(w.status) || str(w.question) })),
          el("span", { class: "row-status needs", text: "Needs you" })));
      }
      box.appendChild(sec);
    }
  }

  // ═══════════════════════════════════════ Pages: Health ═══════════════════════════════════════

  function healthValue(v) {
    if (v == null) return { text: "—", cls: "" };
    if (typeof v === "boolean") return { text: v ? "OK" : "Problem", cls: v ? "ok" : "bad" };
    if (typeof v === "number") return { text: String(v), cls: "" };
    if (typeof v === "string") {
      const cls = /^(ok|online|connected|running|ready|good|healthy|on)$/i.test(v) ? "ok"
        : /(error|fail|offline|down|missing|stopped|unreach)/i.test(v) ? "bad"
        : /(warn|slow|degrad|retry|stale|wait)/i.test(v) ? "warn" : "";
      return { text: v, cls };
    }
    if (typeof v === "object") {
      const ok = v.ok != null ? !!v.ok : v.online != null ? !!v.online : v.running != null ? !!v.running : null;
      const text = str(v.text || v.label || v.status || v.detail || v.state) || (ok == null ? JSON.stringify(v) : ok ? "OK" : "Problem");
      const tone = str(v.tone || v.level).toLowerCase();
      return { text, cls: tone === "warning" || tone === "warn" ? "warn" : ok == null ? "" : ok ? "ok" : "bad" };
    }
    return { text: String(v), cls: "" };
  }

  function kv(label, value, cls, icon) {
    return el("div", { class: "kv" }, el("span", { class: "k" }, icon || null, label), el("span", { class: "v " + (cls || ""), text: value, title: value }));
  }

  function renderHealth() {
    const box = $("#health-body");
    const keepScroll = box.scrollTop;
    box.textContent = "";
    const connected = S.connected !== false;
    const h = S.health && typeof S.health === "object" ? S.health : {};
    const dev = speakerDevice();
    const here = (S.devices || []).find((d) => d && (d.here || d.id === S.you));
    box.appendChild(el("div", { class: "section" }, el("div", { class: "section-title", text: "Connection" }),
      el("div", { class: "card" },
        kv("Hub", connected ? "Connected" : h.paired === false ? "Not paired" : "Not connected", connected ? "ok" : "bad",
          el("span", { class: "dot " + (connected ? "on" : "warn") })),
        S.status_text ? kv("Status", str(S.status_text), "") : null,
        str(h.hub) ? kv("Hub address", str(h.hub).replace(/^https?:\/\//, ""), "") : null,
        kv("This PC", here ? str(here.name) : str(S.you) || str(h.device) || "—", ""),
        kv("Speaker", dev ? str(dev.name) : str(S.speaker) || "None", dev && dev.online === false ? "warn" : ""),
        kv("Voice output", S.muted ? "Muted" : "On", S.muted ? "warn" : "ok"))));

    // Live link details from the bridge (_health): event stream, reconnects, last event, captions, last error.
    const rows = [];
    if (h.mode) rows.push(kv("Mode", h.mode === "local" ? "This PC is the hub" : h.mode === "remote" ? "Remote hub" : "Not paired", ""));
    if (h.events != null && h.events !== "") rows.push(kv("Live events", typeof h.events === "string" ? statusWord(h.events) : h.events ? "Streaming" : "Polling", h.events ? "ok" : "warn"));
    if (typeof h.last_event_age === "number") {
      const a = h.last_event_age;
      rows.push(kv("Last event", a < 2 ? "just now" : a < 90 ? Math.round(a) + " s ago" : a < 5400 ? Math.round(a / 60) + " min ago" : Math.round(a / 3600) + " h ago", a > 600 ? "warn" : ""));
    }
    if (typeof h.reconnects === "number") rows.push(kv("Reconnects", String(h.reconnects), h.reconnects > 3 ? "warn" : ""));
    if (typeof h.captions_open === "boolean") rows.push(kv("Captions", h.captions_open ? "Reading" : "Closed", h.captions_open ? "ok" : ""));
    const known = new Set(["connected", "paired", "mode", "hub", "device", "events", "reconnects", "last_event_age", "last_error", "captions_open", "profile_refused", "devices", "hub_name"]);
    for (const k of Object.keys(h)) {
      if (known.has(k)) continue;
      const v = healthValue(h[k]);
      rows.push(kv(prettyKey(k), v.text, v.cls));
    }
    const services = el("div", { class: "card" }, ...rows);
    if (h.profile_refused) services.appendChild(el("div", { class: "notice bad", text: "Hearwire couldn’t read its saved preferences, so it won’t change them." }));
    if (str(h.last_error)) services.appendChild(el("div", { class: "notice", text: str(h.last_error) }));
    if (rows.length || h.profile_refused || str(h.last_error)) {
      box.appendChild(el("div", { class: "section" }, el("div", { class: "section-title", text: "Link" }), services));
    }

    const devices = (S.devices || []).filter(Boolean);
    const dcard = el("div", { class: "card" });
    if (!devices.length) dcard.appendChild(el("div", { class: "muted small", text: connected ? "No devices are paired with this hub yet." : "Devices show once the hub is connected." }));
    for (const d of devices) {
      const tags = [];
      if (d.here || d.id === S.you) tags.push("This PC");
      if (dev && dev.id === d.id) tags.push("Speaker");
      tags.push(d.online === false ? "Offline" : "Online");
      dcard.appendChild(kv(str(d.name) || str(d.id), tags.join(" · "), d.online === false ? "warn" : "ok",
        el("span", { style: "display:inline-flex;gap:7px;align-items:center" }, el("span", { class: "dot " + (d.online === false ? "off" : "on") }), osIcon(d.platform, d.name))));
    }
    box.appendChild(el("div", { class: "section" }, el("div", { class: "section-title", text: "Devices" }), dcard));
    box.scrollTop = keepScroll;
  }

  // ═══════════════════════════════════════ Pages: Settings ═══════════════════════════════════════

  let saveTimers = {};
  function savePrefs(patch, delay) {
    S.prefs = Object.assign({}, S.prefs, patch);
    applyTheme();
    const k = Object.keys(patch).join(",");
    clearTimeout(saveTimers[k]);
    saveTimers[k] = setTimeout(() => bridge.call("save_prefs", patch), delay || 0);
  }

  function segmented(options, value, onPick, label) {
    const wrap = el("div", { class: "segmented", role: "radiogroup", "aria-label": label });
    for (const o of options) {
      wrap.appendChild(el("button", {
        type: "button", role: "radio", "aria-checked": String(o.id === value), text: o.name,
        onclick: () => {
          for (const b of wrap.children) b.setAttribute("aria-checked", "false");
          wrap.querySelector(`[data-id="${o.id}"]`).setAttribute("aria-checked", "true");
          onPick(o.id);
        },
        "data-id": o.id,
      }));
    }
    return wrap;
  }

  function toggle(label, hint, checked, onChange, id) {
    const input = el("input", { type: "checkbox", class: "switch", role: "switch", id, "aria-label": label });
    input.checked = !!checked;
    input.addEventListener("change", () => onChange(input.checked));
    return el("label", { class: "setting", for: id }, el("span", { class: "label" }, label, hint ? el("small", { text: hint }) : null), input);
  }

  function rangeSetting(label, value, min, max, step, fmt, onInput, id) {
    const out = el("span", { class: "value", text: fmt(value) });
    const input = el("input", { type: "range", class: "range", min, max, step, id, "aria-label": label });
    input.value = value;
    const paint = () => {
      const pct = ((Number(input.value) - min) / (max - min || 1)) * 100;
      input.style.setProperty("--pct", pct + "%");
      out.textContent = fmt(Number(input.value));
    };
    input.addEventListener("input", () => { paint(); onInput(Number(input.value)); });
    paint();
    return el("div", { class: "setting stack" }, el("div", { class: "top" }, el("span", { class: "label", text: label }), out), input);
  }

  function renderSettings() {
    const box = $("#settings-body");
    box.textContent = "";
    const p = prefs();

    // Appearance (MacThemeControls): glass theme, accent, Backdrop opacity, material, glow.
    const appearance = el("div", { class: "card" });
    const glassId = glassThemeOf(p.theme, p.opacity);
    const themeId = (THEMES.find((t) => t.glass === glassId) || THEMES[0]).id;
    appearance.appendChild(el("div", { class: "setting stack" }, el("span", { class: "label", text: "Theme" }),
      segmented(THEMES, themeId, (id) => {
        const th = THEMES.find((t) => t.id === id);
        const keepSystem = str(prefs().theme) === "system" && id !== "light";
        const patch = Object.assign({}, th.save, keepSystem ? { theme: "system" } : null);
        savePrefs(patch);
        const r = $("#set-opacity");
        if (r) { r.value = patch.opacity; r.dispatchEvent(new Event("input")); }
        const sys = $("#set-system");
        if (sys) sys.checked = patch.theme === "system";
      }, "Theme")));
    appearance.appendChild(toggle("Match Windows light or dark", "Follows the Windows app mode.", str(p.theme) === "system",
      (on) => {
        const g = glassThemeOf(prefs().theme, prefs().opacity);
        savePrefs({ theme: on ? "system" : g === "frostedLight" ? "light" : "dark" });
        renderSettings();
      }, "set-system"));

    const sw = el("div", { class: "swatches", role: "radiogroup", "aria-label": "Accent colour" });
    const currentHex = accentHex(p.accent);
    for (const a of ACCENTS) {
      const b = el("button", {
        class: "swatch", type: "button", role: "radio", title: a.name, "aria-label": a.name,
        "aria-checked": String(a.hex === currentHex), style: `--sw:${a.hex}`,
        onclick: () => {
          for (const x of sw.children) x.setAttribute("aria-checked", "false");
          b.setAttribute("aria-checked", "true");
          savePrefs({ accent: a.hex === DEFAULT_HEX ? "" : a.hex });
        },
      });
      sw.appendChild(b);
    }
    appearance.appendChild(el("div", { class: "setting stack" }, el("span", { class: "label", text: "Accent" }), sw));

    const opacityPct = Math.round(opacityFraction(p) * 100);
    appearance.appendChild(rangeSetting("Glass opacity", opacityPct, 0, 100, 1, (v) => Math.round(v) + "%",
      (v) => {
        const before = glassThemeOf(prefs().theme, prefs().opacity);
        savePrefs({ opacity: Math.round(v) }, 140);
        const after = glassThemeOf(prefs().theme, prefs().opacity);
        if (before !== after) {
          const seg = $("#settings-body .segmented[aria-label='Theme']");
          const id = (THEMES.find((t) => t.glass === after) || THEMES[0]).id;
          if (seg) for (const b of seg.children) b.setAttribute("aria-checked", String(b.dataset.id === id));
        }
      }, "set-opacity"));

    const material = typeof p.glass === "string" ? p.glass : p.glass === false ? "none" : "acrylic";
    appearance.appendChild(el("div", { class: "setting stack" }, el("span", { class: "label", text: "Material" }),
      segmented([{ id: "acrylic", name: "Acrylic" }, { id: "mica", name: "Mica" }, { id: "none", name: "Solid" }], material,
        (id) => savePrefs({ glass: id }), "Material")));
    appearance.appendChild(toggle("Speaking glow", "The edge lights up while Bella speaks.", p.glow !== false, (v) => savePrefs({ glow: v }), "set-glow"));
    appearance.appendChild(toggle("Always show glow", "Keep a soft edge glow even when she’s quiet.", !!p.force_glow, (v) => savePrefs({ force_glow: v }), "set-force-glow"));
    box.appendChild(el("div", { class: "section" }, el("div", { class: "section-title", text: "Appearance" }), appearance));

    // Voice.
    const voices = voiceList();
    const vcard = el("div", { class: "card" });
    if (voices.length) {
      const select = el("select", { class: "field", id: "set-voice", "aria-label": "Voice" });
      const cur = currentVoiceId(voices);
      for (const v of voices) {
        const id = voiceId(v);
        const extra = [str(v.accent || v.description || v.style), v.installed === false ? str(v.status) || "Not installed" : ""].filter(Boolean).join(" · ");
        const opt = el("option", { value: id, text: extra ? `${str(v.name) || id} — ${extra}` : str(v.name) || id });
        if (id === cur) opt.selected = true;
        select.appendChild(opt);
      }
      const msg = el("div", { hidden: true });
      select.addEventListener("change", async () => {
        select.disabled = true;
        const r = await bridge.call("set_voice", select.value);
        select.disabled = false;
        if (r && Array.isArray(r.voices)) S.voices = r.voices;
        msg.hidden = !(r && r.ok === false);
        msg.className = "notice bad";
        msg.textContent = (r && str(r.error)) || "Couldn’t change the voice.";
        if (r && r.ok === false) { const c = currentVoiceId(voiceList()); if (c) select.value = c; }
      });
      vcard.appendChild(el("div", { class: "setting stack" }, el("span", { class: "label", text: "Bella’s voice" }), select));
      vcard.appendChild(msg);
    } else {
      vcard.appendChild(el("div", { class: "muted small", text: "Voices load once the hub is connected." }));
    }
    box.appendChild(el("div", { class: "section" }, el("div", { class: "section-title", text: "Voice" }), vcard));

    // Sound mix.
    box.appendChild(el("div", { class: "section" }, el("div", { class: "section-title", text: "Sound mix" }), renderSoundMix()));

    // Pairing (two steps, like the tray: review the hub address, then confirm).
    box.appendChild(renderPairing());

    // About / updates.
    box.appendChild(el("div", { class: "section", id: "update-section" }));
    renderUpdateSection();

    // Window.
    box.appendChild(el("div", { class: "section" }, el("div", { class: "btn-row" },
      el("button", { class: "btn", type: "button", text: "Hide panel", onclick: () => bridge.call("hide_window") }),
      el("button", { class: "btn danger", type: "button", text: "Quit Hearwire", onclick: () => bridge.call("quit_app") }))));
  }

  function renderPairing() {
    const h = S.health && typeof S.health === "object" ? S.health : {};
    const card = el("div", { class: "card" });
    const hub = str(h.hub).replace(/^https?:\/\//, "");
    card.appendChild(kv("Paired hub", S.connected === false ? (h.paired === false ? "Not paired" : "Not connected") : hub || "Connected",
      S.connected === false ? "warn" : "ok"));
    const msg = el("div", { hidden: true });
    const review = el("div", { class: "card", hidden: true, style: "gap:6px" });
    const input = el("input", { class: "field", type: "text", placeholder: "Paste pairing link", "aria-label": "Pairing link", spellcheck: "false" });
    const go = el("button", { class: "btn primary", type: "button", text: "Pair", disabled: true });
    input.addEventListener("input", () => { go.disabled = !input.value.trim(); review.hidden = true; msg.hidden = true; });
    const show = (ok, text) => { msg.hidden = false; msg.className = "notice " + (ok ? "ok" : "bad"); msg.textContent = text; };
    const outcome = (r) => (r && r.ok !== false && !r.error) ? null : str(r && r.error) || "That isn’t a Hearwire pairing link.";
    const pair = async (confirmed) => {
      const url = input.value.trim();
      if (!url) return;
      go.disabled = true;
      go.textContent = confirmed ? "Connecting…" : "Checking…";
      let r;
      try { r = confirmed ? await bridge.strict("pair", url, "", true) : await bridge.strict("pair", url); }
      catch (e) { r = { ok: false, error: str(e && e.message) }; }
      go.textContent = "Pair";
      go.disabled = false;
      if (!confirmed && r && r.review) {
        // The bridge's hub-address review: show each prompt, then connect only on the owner's yes.
        review.textContent = "";
        review.hidden = false;
        review.appendChild(el("div", { class: "notice", text: `Confirm this hub before Hearwire connects: ${str(r.url)}` }));
        for (const pr of Array.isArray(r.prompts) ? r.prompts : []) {
          review.appendChild(el("div", { class: "small" }, el("strong", { text: str(pr.title) }), el("div", { class: "muted", text: str(pr.message) })));
        }
        review.appendChild(el("div", { class: "btn-row" },
          el("button", { class: "btn", type: "button", text: "Cancel", onclick: () => { review.hidden = true; } }),
          el("button", { class: "btn primary", type: "button", text: "Confirm and connect", onclick: () => { review.hidden = true; pair(true); } })));
        return;
      }
      const err = outcome(r);
      if (err) { show(false, err); return; }
      show(true, "Paired. Hearwire is connecting to your hub.");
      input.value = "";
      go.disabled = true;
      if (r && typeof r === "object" && "connected" in r) applyState(r);
      else bridge.call("get_state").then(applyState);
    };
    go.addEventListener("click", () => pair(false));
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); pair(false); } });
    card.appendChild(msg);
    card.appendChild(el("div", { class: "btn-row", style: "flex-wrap:nowrap" }, input, go));
    card.appendChild(review);
    return el("div", { class: "section" }, el("div", { class: "section-title", text: "Pairing" }), card);
  }

  const voiceId = (v) => str(v.id != null ? v.id : v.voice_id != null ? v.voice_id : v.name);
  function voiceList() {
    return (S.voices || []).filter(Boolean).map((v) => (typeof v === "string" ? { id: v, name: v } : v));
  }
  function currentVoiceId(voices) {
    const p = prefs();
    const want = str(S.voice_id || S.voice || p.voice || p.voice_id);
    if (want) return want;
    const active = voices.find((v) => v.selected || v.active || v.current);
    if (active) return voiceId(active);
    const byName = voices.find((v) => str(v.name) && str(v.name) === str(S.speaking && S.speaking.voice_name));
    return byName ? voiceId(byName) : "";
  }

  // core/sound_mix.Mix: voice_volume 10–100, background_level 0–100, muffle 0–100 (0 open … 100 = 250 Hz).
  const MIX_FIELDS = [
    { key: "muffle", label: "Muffle depth", hint: "How muffled music sounds while Bella speaks.", min: 0, max: 100, step: 5 },
    { key: "background_level", label: "Music while speaking", hint: "How loud music stays under her voice.", min: 0, max: 100, step: 5 },
    { key: "voice_volume", label: "Voice volume", hint: "", min: 10, max: 100, step: 5 },
  ];
  const MIX_SKIP = new Set(["available", "filtered", "previewing", "ok", "error", "legacy"]);

  function renderSoundMix() {
    const mix = S.sound_mix && typeof S.sound_mix === "object" ? S.sound_mix : {};
    const card = el("div", { class: "card" });
    if (mix.available === false) {
      card.appendChild(el("div", { class: "muted small", text: "Sound mix settings appear once the speaker is running on this PC." }));
      return card;
    }
    const fields = MIX_FIELDS.filter((f) => typeof mix[f.key] === "number");
    for (const k of Object.keys(mix)) {
      if (MIX_SKIP.has(k) || fields.some((f) => f.key === k) || typeof mix[k] !== "number") continue;
      fields.push({ key: k, label: prettyKey(k), hint: "", min: 0, max: Math.max(100, mix[k]), step: 1 });
    }
    if (!fields.length) card.appendChild(el("div", { class: "muted small", text: "Sound mix settings appear once the speaker is running on this PC." }));
    for (const f of fields) {
      const row = rangeSetting(f.label, mix[f.key], f.min, f.max, f.step, (x) => Math.round(x) + "%",
        (x) => saveMix({ [f.key]: Math.round(x) }), "mix-" + f.key);
      if (f.hint) row.querySelector(".label").appendChild(el("small", { text: f.hint }));
      card.appendChild(row);
    }
    if (mix.filtered === false && fields.length) {
      card.appendChild(el("div", { class: "muted small", text: "Muffle applies when music plays through Hearwire’s filtered route." }));
    }
    const preview = el("button", { class: "btn", type: "button", html: ICON.play });
    preview.appendChild(document.createTextNode(mix.previewing ? "Previewing…" : "Preview"));
    preview.addEventListener("click", async () => {
      preview.disabled = true;
      preview.lastChild.textContent = "Previewing…";
      await bridge.call("preview_sound_mix");
      setTimeout(() => { preview.disabled = false; preview.lastChild.textContent = "Preview"; }, 2500);
    });
    card.appendChild(el("div", { class: "btn-row" }, preview));
    return card;
  }

  function saveMix(patch) {
    S.sound_mix = Object.assign({}, S.sound_mix, patch);
    const k = "mix:" + Object.keys(patch).join(",");
    clearTimeout(saveTimers[k]);
    saveTimers[k] = setTimeout(async () => {
      const r = await bridge.call("save_sound_mix", patch);
      if (r && typeof r === "object" && r.ok !== false) {
        const keep = Object.assign({}, r);
        delete keep.ok;
        S.sound_mix = Object.assign({}, S.sound_mix, keep);
      }
    }, 140);
  }

  /** Keep Settings in step with pushed state without stealing focus from a control in use. */
  function refreshSettingsValues() {
    const active = document.activeElement;
    const voice = $("#set-voice");
    if (voice && voice !== active) {
      const cur = currentVoiceId(voiceList());
      if (cur && voice.value !== cur) voice.value = cur;
    }
    const p = prefs();
    for (const [id, val] of [["#set-glow", p.glow !== false], ["#set-force-glow", !!p.force_glow], ["#set-system", str(p.theme) === "system"]]) {
      const n = $(id);
      if (n && n !== active) n.checked = val;
    }
    renderUpdateSection();
  }

  function updateInfo() {
    const u = S.update || {};
    const installed = str(u.installed);
    const latest = str(u.latest);
    const st = str(u.state).toLowerCase();
    const newer = latest && installed && latest !== installed;
    const available = !u.busy && (typeof u.available === "boolean"
      ? u.available && u.has_artifact !== false
      : st === "available" || st === "ready" || (!!newer && u.has_artifact !== false));
    let progress = typeof u.progress === "number" && isFinite(u.progress) ? u.progress : null;
    if (progress != null && progress > 1) progress /= 100;
    return { u, installed, latest, available, busy: !!u.busy, stage: str(u.stage), progress, error: str(u.error), state: st };
  }
  const buildLabel = (v) => (/^\d+$/.test(v) ? "Build " + v : v);

  const STAGES = { download: "Downloading", downloading: "Downloading", verify: "Verifying", verifying: "Verifying", extract: "Unpacking", extracting: "Unpacking", install: "Installing", installing: "Installing", restart: "Restarting", restarting: "Restarting", check: "Checking", checking: "Checking" };

  function renderUpdateSection() {
    const sec = $("#update-section");
    if (!sec) return;
    const info = updateInfo();
    sec.textContent = "";
    sec.appendChild(el("div", { class: "section-title", text: "About" }));
    const card = el("div", { class: "card" });
    card.appendChild(kv("Hearwire for Windows", info.installed ? buildLabel(info.installed) : "—", ""));
    if (info.latest && info.latest !== info.installed) card.appendChild(kv("Latest", buildLabel(info.latest), info.available ? "ok" : ""));
    if (info.error) card.appendChild(el("div", { class: "notice bad", text: info.error }));
    if (info.busy) {
      const label = STAGES[info.stage.toLowerCase()] || info.stage || "Updating";
      const pct = info.progress != null ? Math.round(clamp01(info.progress) * 100) : null;
      card.appendChild(el("div", { class: "setting stack" },
        el("div", { class: "top" }, el("span", { class: "label", text: label + "…" }), el("span", { class: "value", text: pct != null ? pct + "%" : "" })),
        el("div", { class: "progress" + (pct == null ? " indeterminate" : ""), role: "progressbar", "aria-valuemin": "0", "aria-valuemax": "100", "aria-valuenow": pct != null ? String(pct) : null },
          el("i", { style: pct != null ? `width:${pct}%` : "" }))));
    } else if (info.state === "checking") {
      card.appendChild(el("div", { class: "muted small", text: "Checking for updates…" }));
    } else if (info.available) {
      card.appendChild(el("div", { class: "notice ok", text: `${info.latest ? buildLabel(info.latest) : "An update"} is ready to install.` }));
    } else if (info.installed && !info.error && info.state !== "unchecked") {
      card.appendChild(el("div", { class: "muted small", text: "Hearwire is up to date." }));
    }
    const row = el("div", { class: "btn-row" });
    const check = el("button", { class: "btn", type: "button", html: ICON.refresh, disabled: info.busy || info.state === "checking" });
    check.appendChild(document.createTextNode("Check now"));
    check.addEventListener("click", async () => {
      const before = S.update && S.update.state;
      S.update = Object.assign({}, S.update, { state: "checking", error: "" });
      renderUpdateSection();
      const r = await bridge.call("check_updates");
      S.update = Object.assign({}, S.update, { state: before }, r && typeof r === "object" ? r : {});
      if (S.update.state === "checking") S.update.state = before;
      renderUpdateSection();
      renderNavBadges();
    });
    row.appendChild(check);
    if (info.available && !info.busy) {
      const install = el("button", { class: "btn primary", type: "button", html: ICON.download });
      install.appendChild(document.createTextNode("Update & Restart"));
      install.addEventListener("click", async () => {
        S.update = Object.assign({}, S.update, { busy: true, stage: "downloading", progress: null, error: "" });
        renderUpdateSection();
        const r = await bridge.call("install_update");
        if (r && typeof r === "object") onUpdate(r);
      });
      row.appendChild(install);
    }
    const site = el("button", { class: "link", type: "button", text: "hearwire.com", onclick: () => bridge.call("open_url", "https://hearwire.com") });
    row.appendChild(el("span", { style: "flex:1" }));
    row.appendChild(site);
    card.appendChild(row);
    sec.appendChild(card);
  }

  // ═══════════════════════════════════════ Live meter: MacGlowState port ═══════════════════════════════════════

  const BANDS = [0, 3, 2, 1, 1, 0, 3, 2, 2, 1, 0, 3, 3, 2, 1, 0];
  const DELAYS = [0, 1, 4, 3, 0, 4, 6, 2, 0, 6, 5, 4, 0, 7, 1, 2];
  const ZERO4 = [0, 0, 0, 0];
  const meter = {
    active: false,
    bands: [0, 0, 0, 0],
    stampedAt: 0,      // when the last meter frame arrived
    agc: 0.18,
    history: [],
    histAt: 0,
    pools: new Float64Array(16),
    eyes: 0,
    ramp: 0,
    glow: 0,
    last: 0,
    dirty: true,
  };

  function onMeter(m) {
    const now = performance.now();
    const wasActive = meter.active;
    meter.active = !!m.active;
    meter.stampedAt = now;
    let bands = null;
    if (Array.isArray(m.bands) && m.bands.length >= 4) bands = m.bands.slice(0, 4).map((v) => clamp01(num(v, 0)));
    if (!bands) {
      const rms = Math.max(0, num(m.rms, 0));
      const peak = Math.max(rms, num(m.peak, rms));
      // A gentle automatic gain so raw PCM RMS (≈0.05–0.3) and pre-normalised meter levels (0…1) both read well.
      meter.agc = Math.max(0.18, Math.max(meter.agc * 0.985, peak));
      const lvl = clamp01(Math.pow(rms / meter.agc, 0.8));
      const pk = clamp01(peak / meter.agc);
      const t = now / 1000;
      bands = [
        clamp01(0.62 * pk + 0.38 * lvl),
        clamp01(lvl * (0.86 + 0.14 * Math.sin(t * 9.1))),
        clamp01(lvl * (0.74 + 0.26 * Math.sin(t * 6.3 + 1.7))),
        clamp01((pk - lvl) * 1.4 + 0.42 * lvl),
      ];
    }
    meter.bands = meter.active ? bands : ZERO4;

    // Live text that rides along with the meter.
    const sp = S.speaking = Object.assign({}, S.speaking || {});
    sp.active = meter.active;
    if (typeof m.rms === "number") sp.rms = m.rms;
    if (typeof m.peak === "number") sp.peak = m.peak;
    if ("status_label" in m) sp.status_label = m.status_label;
    if ("title" in m && (m.title || !meter.active)) sp.title = m.title || sp.title;
    if ("agent" in m && m.agent) sp.agent = m.agent;
    if ("platform" in m && m.platform) sp.platform = m.platform;
    if ("voice_name" in m && m.voice_name) sp.voice_name = m.voice_name;
    if (Array.isArray(m.captions)) S.captions = m.captions;
    if (wasActive !== meter.active || "title" in m || "status_label" in m || "agent" in m) { renderHero(); renderStrip(); }
    if (Array.isArray(m.captions)) renderCaptions();
  }

  function stepMeter(now, still) {
    const dt = Math.min(0.15, Math.max(0, (now - (meter.last || now - 16)) / 1000));
    meter.last = now;
    if (now - meter.histAt >= 40) {
      meter.histAt = now;
      meter.history.unshift(meter.active ? meter.bands.slice() : ZERO4);
      if (meter.history.length > 8) meter.history.length = 8;
    }
    const speaking = meter.active;
    const pools = meter.pools;
    let maxPool = 0;
    for (let i = 0; i < 16; i++) {
      if (still) { pools[i] = speaking ? 0.54 : 0; maxPool = Math.max(maxPool, pools[i]); continue; }
      const d = DELAYS[i];
      const sample = meter.history.length > d && speaking ? meter.history[d] : ZERO4;
      const smax = Math.max(sample[0], sample[1], sample[2], sample[3]);
      const target = (0.72 * sample[BANDS[i]] + 0.28 * smax) * (0.83 + 0.17 * Math.sin(i * 7 + 1));
      const tau = target > pools[i] ? 0.045 + 0.011 * (i % 4) : speaking ? 0.088 : 0.2;
      pools[i] += (target - pools[i]) * (1 - Math.exp(-dt / tau));
      if (pools[i] < 0.002) pools[i] = 0;
      if (pools[i] > maxPool) maxPool = pools[i];
    }
    const eyesTarget = speaking ? (still ? 0.68 : 0.24 + 0.76 * maxPool) : 0;
    meter.eyes = still ? eyesTarget : meter.eyes + (eyesTarget - meter.eyes) * (1 - Math.exp(-dt / (eyesTarget > meter.eyes ? 0.08 : 0.22)));
    if (meter.eyes < 0.002) meter.eyes = 0;
    // The wave's ramp eases awake/asleep over ~0.45 s (MacMotion.waveRamp), never popping.
    const rampTarget = speaking || maxPool > 0.004 ? 1 : 0;
    meter.ramp = still ? rampTarget : meter.ramp + (rampTarget - meter.ramp) * (1 - Math.exp(-dt / 0.14));
    if (Math.abs(meter.ramp - rampTarget) < 0.001) meter.ramp = rampTarget;
    return maxPool;
  }

  // ═══════════════════════════════════════ Wave ribbon (MacVoiceWaveform port) ═══════════════════════════════════════

  const WAVE_FLOOR = 0.12;

  function smoothPool(pools, x) {
    const n = pools.length;
    const sample = (i) => 0.25 * pools[Math.max(0, i - 1)] + 0.5 * pools[i] + 0.25 * pools[Math.min(n - 1, i + 1)];
    const pos = clamp01(x) * (n - 1);
    const lo = Math.floor(pos);
    const hi = Math.min(n - 1, lo + 1);
    const f = pos - lo;
    const e = (1 - Math.cos(f * Math.PI)) / 2;
    return sample(lo) * (1 - e) + sample(hi) * e;
  }

  function waveLevels(out, pools, phase, ramp, breath, metered) {
    const count = out.length;
    for (let i = 0; i < count; i++) {
      const x = count === 1 ? 0.5 : i / (count - 1);
      const envelope = Math.pow(Math.sin(Math.PI * x), 0.85);
      const base = metered ? Math.min(1, Math.max(0, smoothPool(pools, x)) * 1.35) : 0.5;
      const swell = 0.6 * Math.sin(2 * Math.PI * (1.15 * x) - phase * 2.3) + 0.4 * Math.sin(2 * Math.PI * (1.9 * x) + phase * 1.55 + 0.7);
      const motion = 0.5 + 0.5 * swell;
      let v = WAVE_FLOOR + (1 - WAVE_FLOOR) * base * envelope * (0.5 + 0.5 * motion);
      v = Math.min(1, Math.max(WAVE_FLOOR, v));
      // Ramp toward the floor; at rest, a gentle breathing swell keeps the line alive.
      const rest = WAVE_FLOOR * breath + 0.035 * envelope * (0.5 + 0.5 * Math.sin(2 * Math.PI * 1.1 * x - phase * 1.2));
      out[i] = rest + (v - rest) * ramp;
    }
    return out;
  }

  function envelopePath(ctx, levels, w, h, scale) {
    const mid = h / 2;
    const n = levels.length;
    const step = w / (n - 1);
    const top = new Array(n);
    for (let i = 0; i < n; i++) top[i] = [step * i, mid - mid * levels[i] * scale];
    const bottom = top.slice().reverse().map((p) => [p[0], 2 * mid - p[1]]);
    ctx.beginPath();
    ctx.moveTo(top[0][0], top[0][1]);
    curveThrough(ctx, top);
    ctx.lineTo(bottom[0][0], bottom[0][1]);
    curveThrough(ctx, bottom);
    ctx.closePath();
  }

  function curveThrough(ctx, pts) {
    for (let i = 0; i < pts.length - 1; i++) {
      const p0 = pts[Math.max(0, i - 1)], p1 = pts[i], p2 = pts[i + 1], p3 = pts[Math.min(pts.length - 1, i + 2)];
      ctx.bezierCurveTo(
        p1[0] + (p2[0] - p0[0]) / 6, p1[1] + (p2[1] - p0[1]) / 6,
        p2[0] - (p3[0] - p1[0]) / 6, p2[1] - (p3[1] - p1[1]) / 6,
        p2[0], p2[1]);
    }
  }

  function edgeFade(ctx, w, c, alpha) {
    const g = ctx.createLinearGradient(0, 0, w, 0);
    const rgba = (a) => `rgba(${c[0]},${c[1]},${c[2]},${a})`;
    g.addColorStop(0, rgba(0));
    g.addColorStop(0.2, rgba(alpha));
    g.addColorStop(0.8, rgba(alpha));
    g.addColorStop(1, rgba(0));
    return g;
  }

  const waveBuf = { front: new Float64Array(36), echo: new Float64Array(36), sFront: new Float64Array(24), sEcho: new Float64Array(24) };

  function drawWave(canvas, front, echo, t, ramp, breath) {
    const ctx = canvas.getContext("2d");
    const w = canvas.width, h = canvas.height;
    if (!w || !h) return;
    ctx.clearRect(0, 0, w, h);
    const blend = (q, s) => q + (s - q) * ramp;
    const pools = meter.pools;
    let metered = false;
    for (let i = 0; i < 16; i++) if (pools[i] > 0.001) { metered = true; break; }
    waveLevels(front, pools, t, ramp, breath, metered);
    waveLevels(echo, pools, t * 0.8 + 2.1, ramp, breath, metered);
    // Echo: wider and fainter, a half-beat behind.
    envelopePath(ctx, echo, w, h, 1.0);
    ctx.fillStyle = edgeFade(ctx, w, T.waveS, blend(0.14, 0.28));
    ctx.fill();
    envelopePath(ctx, front, w, h, 0.78);
    ctx.fillStyle = edgeFade(ctx, w, T.waveP, blend(0.3, 0.62));
    ctx.fill();
    // The bright centre thread ties the ribbon together, even when quiet.
    ctx.beginPath();
    ctx.moveTo(0, h / 2);
    ctx.lineTo(w, h / 2);
    ctx.lineWidth = 1.2 * (window.devicePixelRatio || 1);
    ctx.lineCap = "round";
    ctx.strokeStyle = edgeFade(ctx, w, T.waveP, blend(0.45 * (0.85 + 0.15 * breath), 0.9));
    ctx.stroke();
  }

  // ═══════════════════════════════════════ Perimeter light (PerimeterLight port, GPU canvas) ═══════════════════════════════════════

  const glowLevels = new Float64Array(16);
  let glowWasDrawn = false;

  function roundRectPath(ctx, x, y, w, h, r) {
    r = Math.max(0, Math.min(r, w / 2, h / 2));
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.arcTo(x + w, y, x + w, y + h, r);
    ctx.arcTo(x + w, y + h, x, y + h, r);
    ctx.arcTo(x, y + h, x, y, r);
    ctx.arcTo(x, y, x + w, y, r);
    ctx.closePath();
  }

  function drawGlow(levels, maxLevel, scaleOpening) {
    const canvas = $("#glow");
    const ctx = canvas.getContext("2d");
    const w = canvas.width, h = canvas.height;
    if (!w || !h) return;
    ctx.clearRect(0, 0, w, h);
    if (maxLevel < 0.002) { glowWasDrawn = false; return; }
    glowWasDrawn = true;
    const k = canvas.width / Math.max(1, canvas.clientWidth); // device px per CSS px
    const radius = (ui.mode === "strip" ? canvas.clientHeight / 2 : 18) * k;
    const guide = 0.29 * maxLevel;
    const [r, g, b] = T.perim;
    const grad = ctx.createConicGradient(0, w / 2, h / 2);
    for (let s = 0; s <= 48; s++) {
      const pos = s / 3;
      const i = Math.floor(pos) % 16;
      const j = (i + 1) % 16;
      const frac = pos - Math.floor(pos);
      const mix = frac * frac * (3 - 2 * frac);
      const energy = (levels[i] * (1 - mix) + levels[j] * mix) * (1 - 0.33 * Math.pow(Math.sin(Math.PI * frac), 2));
      const a = Math.min(1, (guide + (1 - guide) * energy) * scaleOpening);
      grad.addColorStop(s / 48, `rgba(${r},${g},${b},${a.toFixed(4)})`);
    }
    ctx.save();
    roundRectPath(ctx, 0, 0, w, h, radius);
    ctx.clip();
    const inset = 1.4 * k;
    // Three soft layers: a wide bloom, Mac's 6 px/14 px body and its crisp 2.4 px/5 px rim. Never clips: blur only.
    const layers = ui.mode === "strip" ? [[6, 14, 0.52], [2.4, 5, 0.64]] : [[14, 30, 0.22], [6, 14, 0.52], [2.4, 5, 0.64]];
    for (const [blur, width, alpha] of layers) {
      ctx.filter = `blur(${(blur * k).toFixed(2)}px)`;
      ctx.globalAlpha = alpha;
      ctx.lineWidth = width * k;
      ctx.strokeStyle = grad;
      roundRectPath(ctx, inset, inset, w - 2 * inset, h - 2 * inset, Math.max(0, radius - k));
      ctx.stroke();
    }
    ctx.restore();
    ctx.filter = "none";
    ctx.globalAlpha = 1;
  }

  // ═══════════════════════════════════════ Frame loop ═══════════════════════════════════════

  let lastCssEyes = -1, lastCssGlow = -1, lastEq = "", lastIdleDraw = 0;
  const eqBars = () => document.querySelectorAll(".eq i");
  // Opacity is written straight onto these nodes (not through a root custom property) so the per-frame change
  // never invalidates the theme-coloured shadows they carry.
  let haloNodes = null, bloomNode = null;

  function frame(nowMs) {
    requestAnimationFrame(frame);
    if (document.hidden) return;
    const still = REDUCED.matches;
    const maxPool = stepMeter(nowMs, still);
    const p = prefs();
    const t = still ? 0 : nowMs / 1000;
    const breath = still ? 1 : 0.86 + 0.14 * (0.5 + 0.5 * Math.sin(t * 1.25));

    const quiet = meter.ramp === 0 && maxPool === 0 && meter.eyes === 0;
    const forceGlow = !!p.force_glow && p.glow !== false;
    // At rest only the breathing line moves: draw it at ~30 fps to stay light.
    if (quiet && !forceGlow && !meter.dirty && nowMs - lastIdleDraw < 33) return;
    lastIdleDraw = nowMs;
    meter.dirty = false;

    // Wave ribbons.
    if (ui.mode === "expanded") {
      if (page() === "home") drawWave($("#wave"), waveBuf.front, waveBuf.echo, t, meter.ramp, breath);
    } else {
      drawWave($("#strip-wave"), waveBuf.sFront, waveBuf.sEcho, t, meter.ramp, breath);
    }

    // Perimeter glow.
    const glowOn = p.glow !== false && (!S.muted || forceGlow);
    let gmax = 0;
    for (let i = 0; i < 16; i++) {
      let v = glowOn ? meter.pools[i] : 0;
      if (forceGlow) v = Math.max(v, 0.16 + 0.07 * Math.sin(t * 1.1 + i * 0.39));
      glowLevels[i] = v;
      if (v > gmax) gmax = v;
    }
    if (gmax > 0.002 || glowWasDrawn) drawGlow(glowLevels, gmax, S.speaking && (S.speaking.opening || /^thinking$/i.test(str(S.speaking.status_label))) ? 0.75 : 1);

    // Portrait halo + inner bloom + equalizer.
    const eyes = Math.round(meter.eyes * 200) / 200;
    if (!haloNodes) { haloNodes = document.querySelectorAll(".portrait .halo"); bloomNode = $(".bloom"); }
    if (eyes !== lastCssEyes) { lastCssEyes = eyes; haloNodes.forEach((n) => { n.style.opacity = String(eyes); }); }
    const bloom = Math.round(Math.min(1, gmax * 1.1) * 200) / 200;
    if (bloom !== lastCssGlow) { lastCssGlow = bloom; bloomNode.style.opacity = String(bloom); }
    if (meter.active || meter.ramp > 0) {
      const bars = eqBars();
      const vals = [meter.pools[0], meter.pools[6], meter.pools[11]];
      const key = vals.map((v) => Math.round(v * 40)).join(",");
      if (key !== lastEq) {
        lastEq = key;
        bars.forEach((b, i) => { b.style.transform = `scaleY(${(0.22 + 0.78 * Math.min(1, vals[i % 3] * 1.25)).toFixed(3)})`; });
      }
    }
  }

  function resizeCanvas(canvas, scale) {
    if (!canvas) return;
    const dpr = (window.devicePixelRatio || 1) * (scale || 1);
    const w = Math.max(1, Math.round(canvas.clientWidth * dpr));
    const h = Math.max(1, Math.round(canvas.clientHeight * dpr));
    if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; meter.dirty = true; }
  }
  function resizeCanvases() {
    resizeCanvas($("#wave"));
    resizeCanvas($("#strip-wave"));
    resizeCanvas($("#glow"), 0.75); // blur hides the lower resolution; keeps the glow cheap on the GPU
    meter.dirty = true;
  }

  // ═══════════════════════════════════════ Click-through hotspots ═══════════════════════════════════════

  let hotspotQueued = false, lastHotspots = "";
  function scheduleHotspots() {
    if (hotspotQueued) return;
    hotspotQueued = true;
    requestAnimationFrame(() => { hotspotQueued = false; reportHotspots(); });
  }

  function reportHotspots() {
    const dpr = window.devicePixelRatio || 1;
    const rectOf = (id, node) => {
      if (!node || node.hidden || node.offsetParent === null && getComputedStyle(node).position !== "fixed") return null;
      const r = node.getBoundingClientRect();
      if (r.width < 1 || r.height < 1) return null;
      return { id, x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height), dpr };
    };
    let rects;
    if (!ui.pinned) {
      const pr = $("#panel").getBoundingClientRect();
      rects = [{ id: "panel", x: Math.round(pr.left), y: Math.round(pr.top), w: Math.round(pr.width), h: Math.round(pr.height), dpr }];
    } else if (ui.mode === "strip") {
      rects = [rectOf("portrait", $("#strip-face")), rectOf("pin", $("#strip-pin")), rectOf("mute", $("#strip-mute")),
        rectOf("skip", $("#strip-skip")), rectOf("expand", $("#strip-expand"))].filter(Boolean);
    } else {
      rects = [rectOf("header", $("#header")), rectOf("pin", $("#btn-pin")), rectOf("portrait", $("#portrait")),
        rectOf("mute", $("#btn-mute")), rectOf("skip", $("#btn-skip"))].filter(Boolean);
    }
    const key = JSON.stringify([ui.pinned, rects]);
    if (key === lastHotspots) return;
    lastHotspots = key;
    bridge.call("report_hotspots", rects);
  }

  // ═══════════════════════════════════════ Interaction wiring ═══════════════════════════════════════

  function setHover(on) {
    if (ui.hovering === on) return;
    ui.hovering = on;
    $("#panel").classList.toggle("hovering", on);
    applyBackdrop();
  }

  function startDragFrom(ev, container) {
    if (ev.button !== 0) return;
    if (ev.target.closest("button, input, select, textarea, a, [role='menu']")) return;
    if (container && !container.contains(ev.target)) return;
    ev.preventDefault();
    bridge.call("start_drag");
  }

  function wire() {
    // Static icons.
    $("#btn-back").innerHTML = ICON.back;
    $("#btn-compact").innerHTML = ICON.collapse;
    $("#btn-close").innerHTML = ICON.close;
    $("#btn-skip").innerHTML = ICON.skip;
    $("#strip-skip").innerHTML = ICON.skip;
    $("#strip-expand").innerHTML = ICON.expand;
    $("#nav-threads").innerHTML = ICON.threads;
    $("#nav-health").innerHTML = ICON.health;
    $("#nav-settings").innerHTML = ICON.gear;
    $("#send").innerHTML = ICON.send;
    setPinned(false, true);
    renderPortrait();
    renderMuteButtons();
    renderNavBadges();
    renderSpeakerPill();

    const panel = $("#panel");
    panel.addEventListener("mouseenter", () => setHover(true));
    panel.addEventListener("mouseleave", () => setHover(false));
    document.addEventListener("mousemove", () => { if (!ui.hovering) setHover(true); }, { passive: true });
    window.addEventListener("focus", () => { ui.focused = true; applyBackdrop(); });
    window.addEventListener("blur", () => { ui.focused = false; applyBackdrop(); });

    $("#header").addEventListener("mousedown", (e) => startDragFrom(e));
    $("#strip").addEventListener("mousedown", (e) => startDragFrom(e));
    $("#strip-middle").addEventListener("dblclick", expand);

    $("#btn-back").addEventListener("click", back);
    $("#btn-pin").addEventListener("click", togglePin);
    $("#strip-pin").addEventListener("click", togglePin);
    $("#btn-compact").addEventListener("click", collapse);
    $("#strip-expand").addEventListener("click", expand);
    $("#strip-face").addEventListener("click", () => { if (!ui.pinned) expand(); });
    $("#btn-close").addEventListener("click", () => bridge.call("hide_window"));
    $("#btn-conn").addEventListener("click", () => push("health"));

    const mute = async () => {
      S.muted = !S.muted;
      lastHeroKey = "";
      renderHero();
      renderStrip();
      const r = await bridge.call("toggle_mute");
      if (typeof r === "boolean") { S.muted = r; lastHeroKey = ""; renderHero(); }
      else if (r && typeof r === "object" && "muted" in r) { S.muted = !!r.muted; lastHeroKey = ""; renderHero(); }
    };
    $("#btn-mute").addEventListener("click", mute);
    $("#strip-mute").addEventListener("click", mute);
    $("#btn-skip").addEventListener("click", () => bridge.call("skip"));
    $("#strip-skip").addEventListener("click", () => bridge.call("skip"));

    $("#speaker-pill").addEventListener("click", () => (ui.popover ? closePopover() : openPopover()));
    $("#speaker-catch").addEventListener("mousedown", closePopover);
    $("#nav-threads").addEventListener("click", () => push("threads"));
    $("#nav-needs").addEventListener("click", () => push("needs"));
    $("#nav-health").addEventListener("click", () => push("health"));
    $("#nav-settings").addEventListener("click", () => push("settings"));

    $("#composer").addEventListener("submit", sendReply);
    $("#reply").addEventListener("input", autoGrow);
    $("#reply").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); sendReply(); }
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        if (ui.popover) { closePopover(); e.preventDefault(); }
        else if (ui.stack.length > 1) { back(); e.preventDefault(); }
      }
      if (e.altKey && e.key === "ArrowLeft") back();
    });

    // Layout changes → canvases and hotspots follow.
    const ro = new ResizeObserver(() => { resizeCanvases(); scheduleHotspots(); });
    ro.observe(panel);
    ro.observe($("#wave"));
    ro.observe($("#strip-wave"));
    window.addEventListener("resize", () => { resizeCanvases(); scheduleHotspots(); });
    panel.addEventListener("transitionend", scheduleHotspots);
    if (REDUCED.addEventListener) REDUCED.addEventListener("change", () => { meter.dirty = true; });
    if (LIGHT_QUERY.addEventListener) LIGHT_QUERY.addEventListener("change", () => { if (str(prefs().theme) === "system") applyTheme(true); });

    resizeCanvases();
    requestAnimationFrame(frame);
  }

  // ═══════════════════════════════════════ Boot ═══════════════════════════════════════

  let started = false;
  async function start() {
    if (started) return;
    started = true;
    const s = await bridge.call("get_state");
    if (s) applyState(s);
    // A slow safety poll: pushes carry live changes; this only heals a missed push.
    setInterval(async () => {
      if (document.hidden) return;
      const next = await bridge.call("get_state");
      if (next) applyState(next);
    }, 15000);
  }

  // Demo data for previewing the page in a plain browser (index.html?demo). Never used inside the app.
  const demo = {
    state: null,
    call(name, args) {
      const s = this.state;
      switch (name) {
        case "get_state": return JSON.parse(JSON.stringify(s));
        case "toggle_mute": s.muted = !s.muted; return s.muted;
        case "pair": return args[2] ? { ok: true } : { ok: false, review: true, url: "https://hub.example.ts.net", prompts: [{ title: "New hub", message: "Hearwire will connect to this hub for the first time." }] };
        case "set_speaker": s.speaker = args[0]; s.devices.forEach((d) => { d.active = d.id === args[0]; }); return true;
        case "save_prefs": Object.assign(s.prefs, args[0]); return { ok: true, prefs: s.prefs };
        case "save_sound_mix": Object.assign(s.sound_mix, args[0]); return true;
        case "get_threads": return { ok: true, threads: [
          { origin: "noble369", thread: "t1", title: "Fix the relay reconnect", agent: "Claude Code", machine: "Noble369", pinned: true, at: Date.now() / 1000 - 120 },
          { origin: "mac-mini", thread: "t2", title: "Site: customize panel polish", agent: "Codex", machine: "Mac mini", at: Date.now() / 1000 - 900 },
          { origin: "wolf", thread: "t3", title: "Nightly backup audit", agent: "Gemini CLI", machine: "wolf", at: Date.now() / 1000 - 7200 },
        ] };
        case "get_thread": return { ok: true, session: { title: "Fix the relay reconnect", agent: "Claude Code" }, messages: [
          { role: "user", text: "The relay drops after sleep. Can you find out why?" },
          { role: "assistant", agent: "Claude Code", text: "Found it: the socket keeps a stale lease after resume. I’m adding a heartbeat and a clean reconnect." },
        ] };
        case "send_reply": return { ok: true };
        case "get_attention": return { ok: true, approvals: [{ id: "a1", tool: "Bash", title: "Run the site build", agent: "Codex", device: "Mac mini", command: "npm run build && npx vercel deploy --prebuilt" }], threads: [], attention_count: 1 };
        case "decide_approval": return { ok: true };
        case "check_updates": return { state: "available", latest: "0.1.0 (build 15)", installed: "0.1.0 (build 14)", available: true, has_artifact: true, busy: false };
        default: return true;
      }
    },
    begin() {
      this.state = {
        connected: true, status_text: "Connected", you: "noble369", speaker: "noble369",
        devices: [
          { id: "noble369", name: "Noble369", platform: "windows", online: true, active: true, here: true },
          { id: "mac-mini", name: "Mac mini", platform: "mac", online: true, active: false },
          { id: "phone", name: "Phone", platform: "ios", online: false, active: false },
        ],
        muted: false,
        speaking: { active: false, status_label: "", title: "Fix the relay reconnect", agent: "Claude Code", platform: "windows", rms: 0, peak: 0, voice_name: "Bella" },
        captions: ["I traced the drop to the lease that survives sleep.", "Adding a heartbeat now, then a clean reconnect when the PC wakes."],
        home_inbox: {
          pinned: [{ origin: "noble369", thread_id: "t1", title: "Fix the relay reconnect", status: "Speaking", agent: "Claude Code" }],
          working: [{ origin: "wolf", thread_id: "t3", title: "Nightly backup audit", status: "Working", agent: "Gemini CLI" }],
          needs_you: [{ origin: "mac-mini", thread_id: "t2", title: "Site: customize panel polish", status: "Approve", agent: "Codex" }],
        },
        attention_count: 1,
        health: { connected: true, paired: true, mode: "remote", hub: "https://hub.example.ts.net", device: "noble369", events: "stream", reconnects: 0, last_event_age: 4, last_error: "", captions_open: true, profile_refused: false },
        prefs: { theme: "dark", accent: "#FF4FB8", glass: "acrylic", glow: true, pinned: false, compact: false, opacity: 70, force_glow: false },
        sound_mix: { voice_volume: 100, background_level: 35, muffle: 80, available: true, filtered: true, previewing: false },
        voices: [{ id: "bella", name: "Bella", accent: "American", installed: true, status: "ready", selected: true }, { id: "diana", name: "Diana", accent: "British", installed: true, status: "ready", selected: false }],
        update: { state: "available", installed: "0.1.0 (build 14)", latest: "0.1.0 (build 15)", available: true, has_artifact: true, busy: false, stage: "", progress: null, error: "" },
        portrait_data_uri: "",
      };
      const q = location.search + location.hash;
      if (/strip/.test(q)) this.state.prefs.compact = true;
      if (/pinned/.test(q)) this.state.prefs.pinned = true;
      const theme = /theme=([\w-]+)/.exec(q);
      if (theme) {
        const th = THEMES.find((t) => t.id === theme[1]);
        Object.assign(this.state.prefs, th ? th.save : { theme: theme[1] });
      }
      start().then(() => {
        const pg = /page=(\w+)/.exec(q);
        if (pg) push(pg[1]);
      });
      let t0 = performance.now();
      setInterval(() => {
        const t = (performance.now() - t0) / 1000;
        const cycle = t % 14;
        const active = cycle < 9;
        const syll = Math.max(0, Math.sin(t * 7.3) * 0.5 + Math.sin(t * 3.1) * 0.35 + 0.25);
        window.__hwPush("meter", {
          active, rms: active ? 0.05 + 0.18 * syll : 0, peak: active ? 0.08 + 0.26 * syll : 0,
          status_label: active ? "Now speaking" : "Last routed", title: "Fix the relay reconnect", agent: "Claude Code",
        });
      }, 40);
    },
  };

  wire();
  if (bridge.api()) start();
  else {
    window.addEventListener("pywebviewready", start, { once: true });
    if (DEMO) setTimeout(() => { if (!bridge.api()) demo.begin(); }, 200);
  }
})();
