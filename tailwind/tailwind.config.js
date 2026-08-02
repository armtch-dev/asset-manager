/** @type {import('tailwindcss').Config} */
module.exports = {
  darkMode: "class",
  content: ["../templates/**/*.html"],
  theme: {
    extend: {
      colors: {
        // Brand palette (pale cyan → gunmetal, owner-approved, PLAN.md §13.8).
        // 50/100/300/500/700 are the five owner-approved hexes and must not
        // change. Unlike the previous blue-cyan palette this one spans the full
        // light→dark range itself, so only the gap steps are derived: 200, 400
        // and 600 are plain OKLCH midpoints of their neighbors (hue via shortest
        // arc). The family is deliberately low-chroma (okC ≈ 0.02–0.03
        // throughout); derived steps keep that chroma envelope rather than
        // saturating toward a "brandier" blue.
        //
        // step  hex      OKLCH  L     C      h      HSL hue
        //   25  #F5FDFD        0.988  0.008  197.0  180.0  (blend white↔50, 65% white)
        //   50  #E0FBFC        0.969  0.028  199.4  182.1  (fixed — pale cyan)
        //  100  #C2DFE3        0.884  0.031  206.7  187.3  (fixed — light blue-gray)
        //  200  #AFC9D2        0.819  0.031  220.7  195.4  (blend 100↔300)
        //  300  #9DB4C0        0.756  0.031  230.5  200.6  (fixed — cool gray-blue)
        //  400  #7C8F99        0.638  0.027  230.7  200.7  (blend 300↔500)
        //  500  #5C6B73        0.518  0.022  231.1  200.9  (fixed — slate)
        //  600  #404E54        0.414  0.020  225.7  198.0  (blend 500↔700)
        //  700  #253237        0.307  0.020  223.4  196.7  (fixed — gunmetal)
        //
        // WCAG contrast (verified via .claude/jobs/93b500ad/tmp/newramp.py):
        // white on 600 = 8.62:1, 600 on white = 8.62:1, 700 on 50 = 12.18:1,
        // 700 on 100 = 9.41:1 (active nav), 300 on zinc-900 = 8.20:1,
        // 400 on zinc-900 = 5.27:1 — all >= AA 4.5:1. Focus ring brand-500 vs
        // white gap = 5.52:1 (>= 3:1 non-text). OKLCH lightness and WCAG
        // luminance are strictly monotone 25→700.
        // On brand-25: 700 = 12.80:1, 600 = 8.36:1, zinc-900 = 17.17:1.
        // brand-25 vs white is only 1.03:1, so white cards sitting on the page
        // wash must carry their own border (border-zinc-200) to read as cards.
        brand: {
          // Derived (blend white↔50): the page canvas. Exists so full-bleed
          // page backgrounds carry only a hint of brand (okC 0.008, ~30% of
          // 50's chroma) and stop competing with the low-chroma slate chrome
          // (600/700 buttons + nav); brand-50 stays reserved for component
          // fills/tints — chips, hover states, selected rows, drop targets.
          25: "#F5FDFD",
          50: "#E0FBFC", // pale cyan
          100: "#C2DFE3", // light blue-gray
          200: "#AFC9D2", // OKLCH midpoint of 100 and 300
          300: "#9DB4C0", // cool gray-blue
          400: "#7C8F99", // OKLCH midpoint of 300 and 500
          500: "#5C6B73", // slate
          600: "#404E54", // OKLCH midpoint of 500 and 700 — primary buttons/links, white text AA
          700: "#253237", // gunmetal — hover/active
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
