() => {
  const links = new Set();
  const urls = new Set();

  const add = v => {
    if (!v) return;
    if (typeof v === 'string') {
      const s = v.trim();
      if (s.startsWith('/') || s.startsWith('http://') || s.startsWith('https://')) urls.add(s);
    } else if (Array.isArray(v)) {
      for (const item of v) add(item);
    } else if (typeof v === 'object') {
      for (const item of Object.values(v)) add(item);
    }
  };

  document.querySelectorAll('a[href], link[rel="preload"], link[rel="prefetch"]').forEach(el => {
    const href = el.getAttribute('href')?.trim();
    if (!href || href.startsWith('#')) return;
    try {
      links.add(new URL(href, document.baseURI).href);
    } catch {
      // Ignore invalid href values.
    }
  });

  add(window.__NEXT_DATA__);

  document
    .querySelectorAll(
      'script[src], link[rel="stylesheet"][href], img[src], source[src], video[src], audio[src]'
    )
    .forEach(el => add(el.getAttribute('src') || el.getAttribute('href')));

  document.querySelectorAll('source[srcset], img[srcset]').forEach(el => {
    const srcset = el.getAttribute('srcset');
    if (!srcset) return;
    srcset.split(',').forEach(part => {
      const url = part.trim().split(/\s+/u)[0];
      add(url);
    });
  });

  return [Array.from(links), Array.from(urls)];
};
