/** @type {import('tailwindcss').Config} */
module.exports = {
  darkMode: "class",
  content: ["../templates/**/*.html"],
  theme: {
    extend: {
      colors: {
        // Brand palette (colorhunt.co/palette/82aae391d8e4bfeaf5eafdfc).
        // 50-400 are the raw palette (200 interpolated); 500-700 are derived darker
        // steps in the same blue family for accessible interactive elements.
        // WCAG contrast (verified): white on 600 = 4.86:1, white on 700 = 6.92:1,
        // 700 on 50 = 6.58:1, 600 on white = 4.86:1 — all >= AA 4.5:1.
        brand: {
          50: "#EAFDFC", // mist
          100: "#BFEAF5", // pale cyan
          200: "#A8E1EC", // interpolated between 100 and 300
          300: "#91D8E4", // cyan
          400: "#82AAE3", // brand blue
          500: "#5E8DD0", // derived
          600: "#4172B8", // derived — primary buttons/links, white text AA
          700: "#315A96", // derived — hover/active
        },
      },
      fontFamily: {
        sans: [
          "InterVariable",
          "Inter",
          "ui-sans-serif",
          "system-ui",
          "-apple-system",
          "Segoe UI",
          "Roboto",
          "sans-serif",
        ],
        mono: [
          "JetBrains Mono",
          "ui-monospace",
          "SFMono-Regular",
          "Menlo",
          "Consolas",
          "monospace",
        ],
      },
    },
  },
  plugins: [],
};
