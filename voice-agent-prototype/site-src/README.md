# callvilo.tech landing page

The page Caddy serves at https://callvilo.tech/ is `../site/`, built from here:

    cd site-src && npm install && npm run build

Commit `site/` with the source: the server never runs Node, `./deploy.sh push` copies `site/`
(deploy/install_site.sh). The page is whole without script; `src/main.jsx` adds the moving parts
using components from React Bits (`src/bits/`, MIT + Commons Clause, see its README).

- `index.html`: every word of the page.
- `public/landing.css`: the page's look, without script.
- `src/enhanced.css`: the moving parts' look.
