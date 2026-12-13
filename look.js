// kuda.: how the reader sees the site, the same on every page.
// Ćirilica: the pages are written in Latin; with Ћирилица chosen, their text turns Cyrillic as it appears, also what the
// page draws later (lists, an event's detail). Words from other languages (The Road, Cinestar), Roman numerals, the logo
// and links stay in Latin. The headings' font (Bricolage Grotesque) has no Cyrillic letters, so they take Onest.
// The choices (Pismo: Latinica / Ћирилица, Tema: Automatska / Svijetla / Tamna) stay in this browser; KUDA_LOOK, at the top
// of each page, has already applied them before anything was drawn.
(function () {
  var L = window.KUDA_LOOK;
  if (!L) return;
  var root = document.documentElement;

  var CYR = { a: "а", b: "б", c: "ц", č: "ч", ć: "ћ", d: "д", đ: "ђ", e: "е", f: "ф", g: "г", h: "х", i: "и", j: "ј", k: "к", l: "л",
    m: "м", n: "н", o: "о", p: "п", r: "р", s: "с", š: "ш", t: "т", u: "у", v: "в", z: "з", ž: "ж" };
  var DIGRAPH = { lj: "љ", nj: "њ", dž: "џ" };
  // words where these letters are two sounds, not one: in|jekcija, nad|živjeti
  var SPLIT = [["injek", 2], ["konjug", 3], ["konjunk", 3], ["vanjez", 3], ["nadž", 3], ["podž", 3], ["odžal", 2]];
  var LATIN_WORD = /^(kuda|tmdb|cinestar|cineplexx|instagram|facebook|google|goatcounter|gigstix|entrio|jumanji|live|online|dj|vip|wi-?fi|dance|party|night|open|stand|up|club)$/i;
  var foreignWord = function (w) {
    return /[qwxyäöüß]/i.test(w) || /th|ch|ck|ph|gh|sh[aeiouy]|([bcdfgklmnprstvz])\1/i.test(w)
      || LATIN_WORD.test(w) || /^(?:[IVXLCDM]{2,}|[VX])$/.test(w);
  };

  function cyrWord(w) {
    var low = w.toLowerCase();
    SPLIT.forEach(function (s) { var i = low.indexOf(s[0]); if (i >= 0) w = w.slice(0, i + s[1]) + "\u0001" + w.slice(i + s[1]); });
    var out = "";
    for (var i = 0; i < w.length; i++) {
      var two = w.slice(i, i + 2), d = DIGRAPH[two.toLowerCase()];
      if (d) { out += two[0] !== two[0].toLowerCase() ? d.toUpperCase() : d; i++; continue; }
      var ch = w[i], c = CYR[ch.toLowerCase()];
      out += c ? (ch !== ch.toLowerCase() ? c.toUpperCase() : c) : ch === "\u0001" ? "" : ch;
    }
    return out;
  }

  function toCyr(text) {
    if (!/[a-zčćđšž]/i.test(text)) return text;
    var prev = false;  // a capitalised word right after a foreign one stays Latin too ("The Road")
    return text.split(/(\s+)/).map(function (chunk) {
      if (/:\/\/|www\.|@|\.(?:com|ba|rs|org|net|me)\b/i.test(chunk)) { prev = false; return chunk; }
      return chunk.replace(/[a-zčćđšž]+|[^a-zčćđšž]+/gi, function (tok) {
        if (!/[a-zčćđšž]/i.test(tok)) { if (/\S/.test(tok)) prev = false; return tok; }
        var keep = foreignWord(tok) || (prev && /^[A-ZČĆĐŠŽ]/.test(tok));
        prev = keep;
        return keep ? tok : cyrWord(tok);
      });
    }).join("");
  }

  var latinOnly = function (el) { return !el || !!el.closest("script,style,code,textarea,input,.logo,[data-latin]"); };
  var ATTRS = ["placeholder", "aria-label", "title", "alt"];
  function cyrillize(node) {
    if (node.nodeType === 3) {
      if (!latinOnly(node.parentElement)) { var v = toCyr(node.nodeValue); if (v !== node.nodeValue) node.nodeValue = v; }
      return;
    }
    if (node.nodeType !== 1 || latinOnly(node)) return;
    var walk = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
    for (var n = walk.nextNode(); n; n = walk.nextNode()) cyrillize(n);
    [node].concat([].slice.call(node.querySelectorAll("[placeholder],[aria-label],[title],[alt]"))).forEach(function (el) {
      if (latinOnly(el)) return;
      ATTRS.forEach(function (a) { var v = el.getAttribute(a); if (v) { var c = toCyr(v); if (c !== v) el.setAttribute(a, c); } });
    });
  }

  if (L.cyr) {
    var font = document.createElement("link");
    font.rel = "stylesheet";
    font.href = "https://fonts.googleapis.com/css2?family=Onest:wght@500..800&display=swap";
    document.head.appendChild(font);
    root.style.setProperty("--display", '"Onest", "Inter", system-ui, sans-serif');
    document.title = toCyr(document.title);
    cyrillize(document.body);
    new MutationObserver(function (changes) {
      changes.forEach(function (m) { if (m.type === "characterData") cyrillize(m.target); else m.addedNodes.forEach(cyrillize); });
    }).observe(document.body, { childList: true, subtree: true, characterData: true });
  }
  root.classList.remove("cyr-wait");  // the page was hidden until its text was Cyrillic

  // The switches: "Ћир"/"Lat" in the home page's header, and Pismo and Tema in every page's footer
  var setScript = function (cyr) { if (cyr !== L.cyr) { L.mem("kuda.pismo", cyr ? "cirilica" : "latinica"); location.reload(); } };
  var head = document.getElementById("script-toggle");
  if (head) {
    head.hidden = false;
    head.textContent = L.cyr ? "Lat" : "Ћир";
    head.setAttribute("aria-label", L.cyr ? "Latinica" : "Ćirilica");
    head.addEventListener("click", function () { setScript(!L.cyr); });
  }
  [].forEach.call(document.querySelectorAll("[data-pismo]"), function (b) {
    b.setAttribute("aria-pressed", String((b.getAttribute("data-pismo") === "cirilica") === L.cyr));
    b.addEventListener("click", function () { setScript(b.getAttribute("data-pismo") === "cirilica"); });
  });
  var temas = [].slice.call(document.querySelectorAll("[data-tema]"));
  var showTema = function () { temas.forEach(function (b) { b.setAttribute("aria-pressed", String(b.getAttribute("data-tema") === L.tema())); }); };
  temas.forEach(function (b) {
    b.addEventListener("click", function () {
      var t = b.getAttribute("data-tema");
      L.mem("kuda.tema", t === "auto" ? "" : t);
      L.paint();
      showTema();
    });
  });
  showTema();
})();
