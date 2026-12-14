(() => {
  const root = document.documentElement;
  const colorScheme = document.querySelector('meta[name="color-scheme"]');

  function applyTheme(dark) {
    if (dark) root.dataset.theme = 'dark';
    else delete root.dataset.theme;
    colorScheme.content = dark ? 'dark' : 'light';
  }

  try {
    applyTheme(localStorage.getItem('radar-theme') === 'dark');
  } catch {}

  document.addEventListener('DOMContentLoaded', () => {
    document.getElementById('theme-toggle')?.addEventListener('click', () => {
      const dark = root.dataset.theme !== 'dark';
      applyTheme(dark);
      try {
        localStorage.setItem('radar-theme', dark ? 'dark' : 'light');
      } catch {}
    });
  });
})();
