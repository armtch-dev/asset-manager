/** @type {import('tailwindcss').Config} */
module.exports = {
  darkMode: "class",
  content: ["../templates/**/*.html"],
  theme: {
    extend: {
      colors: {
        // Brand palette "harbor" (mist -> petrol), adopted 2026-08-01 after the
        // owner rejected the 13.8 slate palette's light mode as flat and
        // lifeless (near-white canvas + gunmetal buttons read as no depth /
        // disabled chrome). Same cyan heritage hue family (~197-201 deg), but
        // with real chroma at the interactive end: 600/700 are petrol, not
        // gunmetal, so primary buttons and links carry the brand. Depth comes
        // from layering, not decoration: 50 is a visibly-below-white canvas
        // (1.11:1 vs white) that white cards + hairline shadows sit on.
        //
        // step  hex      role
        //   50  #EEF4F6  page canvas (light mode)
        //  100  #D9E8ED  tint fills, active-nav bg, hovers
        //  200  #B6D2DC  tint borders
        //  300  #89B4C4  dark-mode secondary accent text
        //  400  #5C93A9  dark-mode accents, input focus border
        //  500  #337391  focus ring (light)
        //  600  #1D5D7B  primary buttons, links (white text)
        //  700  #16455A  hover/active, active-nav text
        //
        // WCAG (verified in-session, 2026-08-01): white on 600 = 7.23:1,
        // white on 700 = 10.33:1, 700 on 100 = 8.22:1 (active nav),
        // 700 on 50 = 9.30:1, 500 vs white = 5.25:1 (focus, >= 3:1 non-text),
        // 300 on zinc-900 = 7.92:1, 400 on zinc-900 = 5.23:1 — all >= AA.
        // Luminance strictly monotone 50->700. Canvas 50 vs white cards =
        // 1.11:1: enough separation to read as layers; cards keep their
        // border and gain a hairline shadow (input.css .card) for depth.
        brand: {
          50: "#EEF4F6", // mist — page canvas
          100: "#D9E8ED",
          200: "#B6D2DC",
          300: "#89B4C4",
          400: "#5C93A9",
          500: "#337391", // focus ring
          600: "#1D5D7B", // petrol — primary buttons/links, white text AA
          700: "#16455A", // deep petrol — hover/active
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
