// Configuration of the documentation site (Blume, built on Astro + Vite).
// Published to GitHub Pages from .github/workflows/docs.yml.
import { defineConfig } from "blume";

export default defineConfig({
  title: "Devflowctl",
  description:
    "CLI, MCP server and Python library for Jira, GitLab and Confluence workflows: " +
    "declarative TOML profiles, dry-run by default with post-write verification, " +
    "end-to-end task closure, CI inspection and section-level Confluence publishing.",

  content: {
    root: "../docs",
    exclude: ["**/_*", "**/.*", "BACKLOG*.md", "SPEC*.md"],
  },

  deployment: {
    base: "/devflowctl",
    site: "https://docs.keyfire.ru",
  },

  github: {
    owner: "keyfire",
    repo: "devflowctl",
  },

  search: {
    provider: "flexsearch",
  },

  lastModified: true,

  // Yandex.Metrika counter 110620738 shared across docs.keyfire.ru.
  analytics: {
    scripts: [
      {
        content: `(function(m,e,t,r,i,k,a){m[i]=m[i]||function(){(m[i].a=m[i].a||[]).push(arguments)};
m[i].l=1*new Date();
for (var j = 0; j < document.scripts.length; j++) { if (document.scripts[j].src === r) { return; } }
k=e.createElement(t),a=e.getElementsByTagName(t)[0],k.async=1,k.src=r,a.parentNode.insertBefore(k,a)})
(window, document, "script", "https://mc.yandex.ru/metrika/tag.js", "ym");
ym(110620738, "init", { clickmap: true, trackLinks: true, accurateTrackBounce: true });`,
      },
    ],
  },

  i18n: {
    defaultLocale: "en",
    locales: [
      { code: "en", label: "English" },
      { code: "ru", label: "Русский" },
    ],
    parser: "dot",
  },

  navigation: {
    featured: [
      {
        label: "Elemctl",
        href: "https://docs.keyfire.ru/elemctl/ru/",
        icon: "upload-cloud",
      },
      {
        label: "XBSL",
        href: "https://docs.keyfire.ru/xbsl/ru/",
        icon: "spell-check",
      },
      {
        label: "EDT-Bridge",
        href: "https://docs.keyfire.ru/edt-bridge/ru/",
        icon: "plug",
      },
      {
        label: "GitHub",
        href: "https://github.com/keyfire/devflowctl",
        icon: "github",
      },
    ],
  },

  theme: {
    // Emerald palette (emerald-600 light / emerald-500 dark), valid CSS hex for OG renderer.
    accent: { light: "#059669", dark: "#10b981" },
    fonts: { mono: "geist-mono" },
  },
});
