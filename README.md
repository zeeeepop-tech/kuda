# kuda.

Culture events in Banja Luka (theatre, concerts, film, exhibitions, talks), collected every morning and published at https://kudaugrad.com.

- `collect.py` reads the venues' own websites (Narodno pozorište RS, Banski dvor, Gradsko pozorište Jazavac, Dječije pozorište RS, SC Borik, Gigstix, Cinestar), the Google Sheet (events added by hand or through kudaugrad.com/dodaj, Cineplexx Palas' weekly programme, hidden events, offers, carousel titles) and the venues' Instagram posts (the radar). It keeps culture only and writes `data/events.json` and `data/events.js`.
- `build.py` turns them into the site in `_site/`: the lists, a page for each event, resized pictures, the sitemap and the daily Instagram pictures.
- `index.html` is the home page, `look.js` the theme and Ćirilica on every page, `sw.js` keeps the programme on the phone for offline use.
- `mapa/` is the illustrated city map at kudaugrad.com/mapa: a ready-made page that `build.py` copies as it is. It reads `data/events.json`, so the events on it are always today's. Its places are in `mapa/mjesta.json`, made by the editable list of places; a newer `mjesta.json` uploaded to `mapa/` replaces them.
- `frida/` is a test page at kudaugrad.com/frida, copied as it is. Nothing links to it, it is left out of the sitemap, and its pages ask search engines not to list them. Delete the folder to take it down.
- `rules.json` keeps or hides events by words in their titles and sets the points for Preporuka dana; `images.json` gives events or venues better pictures.
- `.github/workflows/daily.yml` runs both every morning and after every upload, and publishes the site. It uses three secrets: `SHEET_URL`, `TMDB_API_KEY` and `IG_TOKEN`. Each run lists its problems on its page in the Actions tab.

Run it on your own computer: `python3 collect.py`, then open `index.html`. `python3 build.py` (needs Pillow) builds the whole site into `_site/`.
