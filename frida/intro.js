/* Uvod pri dolasku na stranicu: poruka u tri kratke scene, oko 4,6 s. Dodir, Enter ili Escape ga preskaču.
   Uz „smanji kretanje“ nema animacije: dvije sekunde stoji jedna mirna slika s porukom, pa aplikacija.
   Izgled i tok su u site.css; ovdje se uvod samo sastavi, pokrene i skloni. */
(() => {
  'use strict';
  const html = document.documentElement, app = document.getElementById('app');
  const clear = () => { html.classList.remove('intro-on', 'intro-play'); clearTimeout(window.__introFail); };
  // bez .intro-on stranica je već prikazana (uvod je stigao prekasno), pa se ne pokreće preko nje
  if (!app || !html.classList.contains('intro-on')) { clear(); return; }

  const reduced = !!(window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches);
  // stvari u žutoj sceni: fotografija, mjesto sredine (x, y u procentima ekrana), nagib u stepenima, prečnik u pikselima
  const things = [['stolica', 22, 20, -8, 104], ['reket', 76, 15, 10, 92], ['lampa', 84, 36, -6, 84], ['lopta-1', 15, 65, 12, 96], ['solja', 28, 81, -10, 108], ['jelen', 76, 74, 8, 100]];
  // poruka: dvije crne scene po dva reda, pa riječ u žutoj sceni; ispod znaka stoji naljepnica iz zaglavlja
  const first = ['Što ti', 'ne treba,'], second = ['brzo dobije', 'novi dom.'], call = 'Pokloni.';
  const tag = 'sve je <span lang="en">free</span>', whole = first.concat(second).join(' ');
  const rows = a => a.map(t => `<span>${t}</span>`).join('');
  const el = document.createElement('div');
  el.id = 'intro';
  el.className = reduced ? 'intro' : 'intro wait';
  el.setAttribute('role', 'region');
  el.setAttribute('aria-label', 'Uvod');
  el.innerHTML =
    `<p class="vh">${whole} ${call} Frida: ${tag}.</p>` +
    `<div class="in-a" aria-hidden="true"><p class="in-l1">${rows(first)}</p><p class="in-l2">${rows(second)}</p></div>` +
    '<div class="in-b" aria-hidden="true">' +
      things.map(([id, x, y, r, s], i) => `<img class="in-st" src="img/${id}.jpg" alt="" decoding="async" style="--x:${x}%;--y:${y}%;--r:${r}deg;--s:${s}px;--d:${i * 40}ms">`).join('') +
      `<p class="in-go">${call}</p></div>` +
    `<div class="in-c" aria-hidden="true"><p class="in-logo">frida</p><p class="in-tag"><span>${tag}</span></p><p class="in-msg">${whole}</p></div>` +
    '<button type="button" class="in-skip" aria-label="Preskoči uvod">Preskoči</button>';
  app.appendChild(el);

  const behind = [document.getElementById('screens'), document.getElementById('tabs')].filter(Boolean);
  behind.forEach(n => { n.inert = true; });
  let timer = 0, over = false;

  function end() {
    if (over) return;
    over = true;
    clearTimeout(timer);
    const inside = el.contains(document.activeElement);
    el.remove();
    behind.forEach(n => { n.inert = false; });
    clear();
    if (inside) { const h = document.querySelector('#s-stvari [data-focus]'); if (h) h.focus({ preventScroll: true }); }
  }

  // Kuda veliki znak slijeće: na logo u zaglavlju. Mjeri se bez animacije, jer ona znak pomjera i prije nego što krene.
  function aim() {
    const home = document.getElementById('s-stvari'), wm = home && home.querySelector('.wordmark'), logo = el.querySelector('.in-logo');
    const to = wm && home.classList.contains('on') ? wm.getBoundingClientRect() : null;
    if (!to || !to.width) return false;
    const cs = getComputedStyle(wm), size = parseFloat(cs.fontSize), line = parseFloat(cs.lineHeight);
    if (line > 0) logo.style.lineHeight = String(line / size); // isti odnos reda i slova, pa se umanjeni znak poklopi s logom
    const k = size / parseFloat(getComputedStyle(logo).fontSize);
    logo.style.animation = 'none';
    const from = logo.getBoundingClientRect();
    logo.style.animation = '';
    el.style.setProperty('--fx', (to.left + to.width / 2 - from.left - from.width / 2).toFixed(2) + 'px');
    el.style.setProperty('--fy', (to.top + to.height / 2 - from.top - from.height / 2).toFixed(2) + 'px');
    el.style.setProperty('--fk', k.toFixed(4));
    return true;
  }

  function start() {
    if (over) return;
    if (reduced) { timer = setTimeout(end, 2000); return; }
    html.classList.add('intro-play');
    html.classList.remove('intro-on');
    el.className = 'intro play';
    if (!aim()) el.classList.add('nofly');
    const land = parseFloat(getComputedStyle(html).getPropertyValue('--in-e')) || 4050;
    timer = setTimeout(end, land + 700); // ako kraj animacije ne javi, uvod se svejedno skloni
  }

  el.addEventListener('animationend', e => { if (e.target.classList.contains('in-logo') && e.animationName !== 'in-word') end(); });
  el.addEventListener('click', end);
  document.addEventListener('keydown', e => { if (!over && (e.key === 'Escape' || e.key === 'Enter')) end(); });
  // riječi kreću tek kad je font tu, da se slova ne zamijene usred uvoda; čeka se najduže 0,9 s
  const font = document.fonts && document.fonts.load ? document.fonts.load('700 60px Fredoka', whole) : Promise.resolve();
  Promise.race([font, new Promise(r => setTimeout(r, 900))]).then(start, start);
})();
