(function () {
  try {
    var pref = window.localStorage.getItem('oms-color-scheme');
    var meta = document.querySelector('meta[name="color-scheme"]');
    if (pref === 'light' || pref === 'dark') {
      document.documentElement.dataset.theme = pref;
      if (meta) meta.setAttribute('content', pref);
    } else {
      var isDark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
      document.documentElement.dataset.theme = isDark ? 'dark' : 'light';
      if (meta) meta.setAttribute('content', 'light dark');
    }
  } catch (_err) {
    document.documentElement.dataset.theme = 'light';
  }
})();
