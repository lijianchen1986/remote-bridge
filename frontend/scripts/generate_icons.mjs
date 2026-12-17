import { chromium } from "playwright-core";
import { mkdirSync } from "node:fs";
import { resolve } from "node:path";

const output = resolve(import.meta.dirname, "../public/icons");
mkdirSync(output, { recursive: true });
const mark = `<g fill="none" stroke-linecap="round" stroke-linejoin="round">
  <path d="M142 154 270 256 142 358" stroke="url(#mint)" stroke-width="46"/>
  <path d="M296 358h92" stroke="#eef8f5" stroke-width="38"/>
</g>`;
const edge =
  "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
const browser = await chromium.launch({ executablePath: edge, headless: true });
try {
  const page = await browser.newPage({ viewport: { width: 512, height: 512 } });
  for (const { name, size, safe } of [
    { name: "icon-192.png", size: 192, safe: false },
    { name: "icon-512.png", size: 512, safe: false },
    { name: "icon-maskable-512.png", size: 512, safe: true },
    { name: "apple-touch-icon.png", size: 180, safe: false },
  ]) {
    const glyph = safe
      ? `<g transform="translate(76 76) scale(.70)">${mark}</g>`
      : mark;
    await page.setViewportSize({ width: size, height: size });
    await page.setContent(`<!doctype html><style>
      html,body{margin:0;width:100%;height:100%;overflow:hidden}
      svg{display:block;width:100%;height:100%}
    </style>
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
      <defs>
        <linearGradient id="bg" x1="40" y1="24" x2="470" y2="500" gradientUnits="userSpaceOnUse">
          <stop stop-color="#163630"/><stop offset=".55" stop-color="#0d1d25"/><stop offset="1" stop-color="#091117"/>
        </linearGradient>
        <linearGradient id="mint" x1="132" y1="138" x2="386" y2="392" gradientUnits="userSpaceOnUse">
          <stop stop-color="#8af4d1"/><stop offset="1" stop-color="#54c7df"/>
        </linearGradient>
        <radialGradient id="glow" cx="0" cy="0" r="1" gradientTransform="translate(385 90) rotate(132) scale(320)">
          <stop stop-color="#54cfaa" stop-opacity=".22"/><stop offset="1" stop-color="#54cfaa" stop-opacity="0"/>
        </radialGradient>
      </defs>
      <rect width="512" height="512" fill="url(#bg)"/>
      <rect width="512" height="512" fill="url(#glow)"/>
      <rect x="54" y="54" width="404" height="404" rx="108" fill="#0b141b" fill-opacity=".45" stroke="#86e8cc" stroke-opacity=".12" stroke-width="2"/>
      ${glyph}
    </svg>`);
    await page.screenshot({ path: resolve(output, name), omitBackground: false });
  }
} finally {
  await browser.close();
}
