# Third-party notices

The files in `boards/` and `variants/`, the front-end control sequence in
`include/heltec_v4_fem.h`, and the battery divider ratios in
`platformio.ini` are derived from
MeshCore (https://github.com/meshcore-dev/MeshCore), used under the MIT
License:

    MIT License

    Copyright (c) 2025 Scott Powell / rippleradios.com

    Permission is hereby granted, free of charge, to any person obtaining a copy
    of this software and associated documentation files (the "Software"), to deal
    in the Software without restriction, including without limitation the rights
    to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
    copies of the Software, and to permit persons to whom the Software is
    furnished to do so, subject to the following conditions:

    The above copyright notice and this permission notice shall be included in all
    copies or substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
    IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
    FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
    AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
    LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
    OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
    SOFTWARE.

Libraries fetched at build time keep their own licenses:
- RadioLib (MIT) — https://github.com/jgromes/RadioLib
- heltec-eink-modules — https://github.com/todd-herbert/heltec-eink-modules

Fonts in `hub/web/assets/fonts/` (Inter, Space Grotesk, JetBrains Mono) are
licensed under the SIL Open Font License 1.1; the license texts are in
`hub/web/assets/fonts/OFL-LICENSES.txt`. They were taken from the Fontsource
packages (@fontsource-variable/*).

The PageForce logos, symbol, app icons and E290 startup screen
(`hub/web/assets/logo/`, `hub/web/assets/icons-app/`, `favicon.ico`,
`include/pf_startup_e290.h`, and the pager bitmaps generated from
`pageforce-symbol-black.svg`) come from the PageForce Production Asset Kit
v1.0 and belong to PageForce. The outline icons in `hub/web/assets/icons.svg`
were drawn for this project.

## jsQR

`hub/web/assets/vendor/jsQR.js` is jsQR 1.4.0 (https://github.com/cozmo/jsQR),
used by the pager desk to read pager QR codes from the webcam. It is licensed
under the Apache License 2.0; the full text is in
`hub/web/assets/vendor/jsQR-LICENSE.txt`.

## ESP-IDF QR code component

The pager draws its QR code with the `qrcode` component that ships inside the
ESP32 Arduino core (ESP-IDF, Apache License 2.0). Nothing from it is copied
into this repository.


## Report fonts and ReportLab

`hub/report_assets/*.ttf` are static instances of the same Inter, Space
Grotesk and JetBrains Mono fonts as the web app (SIL Open Font License 1.1,
`hub/report_assets/OFL-LICENSES.txt`), made with fontTools so the PDF library
can embed them. PDFs are built with ReportLab (BSD licence), installed from
`requirements.txt`, not copied here.
