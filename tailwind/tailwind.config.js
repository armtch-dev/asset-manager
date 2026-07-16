/** @type {import('tailwindcss').Config} */
module.exports = {
  darkMode: "class",
  content: ["../templates/**/*.html"],
  theme: {
    extend: {
      colors: {
        // Brand palette (colorhunt.co/palette/82aae391d8e4bfeaf5eafdfc).
        // 50/100/300/400 are the owner-approved palette hexes (PLAN.md §13.8) and
        // must not change. 200 is the OKLCH midpoint of 100 and 300. 500-700 are
        // derived in OKLCH by continuing the 300→400 lightness/chroma trajectory,
        // with hue walked slightly BACK toward the cyan tints (okH 257°→249°, i.e.
        // HSL 215°→208°) so the dark interactive colors visually bridge the
        // palette's built-in cyan(≈189°)→steel(215°) hue seam instead of drifting
        // further from it (old 500-700 sat at HSL 215-216°, reading as a second,
        // unrelated indigo family — ux-review-2026-07 H5).
        //
        // step  hex      OKLCH  L     C      h      HSL hue
        //   50  #EAFDFC        0.980  0.020  193.0  176.8  (fixed)
        //  100  #BFEAF5        0.910  0.047  215.0  192.2  (fixed)
        //  200  #A8E1ED        0.875  0.060  212.0  190.4  (blend 100↔300)
        //  300  #91D8E4        0.839  0.073  209.2  188.7  (fixed)
        //  400  #82AAE3        0.731  0.094  257.2  215.3  (fixed)
        //  500  #6192CE        0.650  0.105  254.2  213.0  (derived)
        //  600  #3674B3        0.548  0.118  251.1  210.2  (derived)
        //  700  #1E5B91        0.460  0.107  249.2  208.2  (derived)
        //
        // WCAG contrast (verified via .claude/jobs/93b500ad/tmp/ramp.py):
        // white on 600 = 4.88:1, 600 on white = 4.88:1, 700 on 50 = 6.74:1,
        // 300 on zinc-900 = 11.09:1 — all >= AA 4.5:1. OKLCH lightness and WCAG
        // luminance are strictly monotone 50→700.
        brand: {
          50: "#EAFDFC", // mist
          100: "#BFEAF5", // pale cyan
          200: "#A8E1ED", // OKLCH midpoint of 100 and 300
          300: "#91D8E4", // cyan
          400: "#82AAE3", // brand blue
          500: "#6192CE", // derived
          600: "#3674B3", // derived — primary buttons/links, white text AA
          700: "#1E5B91", // derived — hover/active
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
