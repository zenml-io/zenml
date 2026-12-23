/* mcp-kit v1.0.0 — vanilla helpers for MCP App views (Kitaru, ZenML).
   No framework, no dependencies, no network. Bridge-agnostic: functions that talk to the
   host take a callback, so the Kitaru hand bridge and the ZenML `App` SDK both plug in.
   Exposes `window.MCPKit`. Icons: Lucide (ISC/MIT), only the glyphs the three views use. */
(function () {
  "use strict";

  const ICONS = {
      "lightbulb": '<path d="M15 14c.2-1 .7-1.7 1.5-2.5 1-.9 1.5-2.2 1.5-3.5A6 6 0 0 0 6 8c0 1 .2 2.2 1.5 3.5.7.7 1.3 1.5 1.5 2.5"/><path d="M9 18h6"/><path d="M10 22h4"/>',
      "list-tree": '<path d="M8 5h13"/><path d="M13 12h8"/><path d="M13 19h8"/><path d="M3 10a2 2 0 0 0 2 2h3"/><path d="M3 5v12a2 2 0 0 0 2 2h3"/>',
      "scan-search": '<path d="M3 7V5a2 2 0 0 1 2-2h2"/><path d="M17 3h2a2 2 0 0 1 2 2v2"/><path d="M21 17v2a2 2 0 0 1-2 2h-2"/><path d="M7 21H5a2 2 0 0 1-2-2v-2"/><circle cx="12" cy="12" r="3"/><path d="m16 16-1.9-1.9"/>',
      "blocks": '<path d="M10 22V7a1 1 0 0 0-1-1H4a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-5a1 1 0 0 0-1-1H2"/><rect x="14" y="2" width="8" height="8" rx="1"/>',
      "flask-conical": '<path d="M14 2v6a2 2 0 0 0 .245.96l5.51 10.08A2 2 0 0 1 18 22H6a2 2 0 0 1-1.755-2.96l5.51-10.08A2 2 0 0 0 10 8V2"/><path d="M6.453 15h11.094"/><path d="M8.5 2h7"/>',
      "gauge": '<path d="m12 14 4-4"/><path d="M3.34 19a10 10 0 1 1 17.32 0"/>',
      "server": '<rect width="20" height="8" x="2" y="2" rx="2" ry="2"/><rect width="20" height="8" x="2" y="14" rx="2" ry="2"/><line x1="6" x2="6.01" y1="6" y2="6"/><line x1="6" x2="6.01" y1="18" y2="18"/>',
      "list-checks": '<path d="M13 5h8"/><path d="M13 12h8"/><path d="M13 19h8"/><path d="m3 17 2 2 4-4"/><path d="m3 7 2 2 4-4"/>',
      "settings": '<path d="M9.671 4.136a2.34 2.34 0 0 1 4.659 0 2.34 2.34 0 0 0 3.319 1.915 2.34 2.34 0 0 1 2.33 4.033 2.34 2.34 0 0 0 0 3.831 2.34 2.34 0 0 1-2.33 4.033 2.34 2.34 0 0 0-3.319 1.915 2.34 2.34 0 0 1-4.659 0 2.34 2.34 0 0 0-3.32-1.915 2.34 2.34 0 0 1-2.33-4.033 2.34 2.34 0 0 0 0-3.831A2.34 2.34 0 0 1 6.35 6.051a2.34 2.34 0 0 0 3.319-1.915"/><circle cx="12" cy="12" r="3"/>',
      "panel-left": '<rect width="18" height="18" x="3" y="3" rx="2"/><path d="M9 3v18"/>',
      "plus": '<path d="M5 12h14"/><path d="M12 5v14"/>',
      "chevrons-up-down": '<path d="m7 15 5 5 5-5"/><path d="m7 9 5-5 5 5"/>',
      "search": '<path d="m21 21-4.34-4.34"/><circle cx="11" cy="11" r="8"/>',
      "git-fork": '<circle cx="12" cy="18" r="3"/><circle cx="6" cy="6" r="3"/><circle cx="18" cy="6" r="3"/><path d="M18 9v2c0 .6-.4 1-1 1H7c-.6 0-1-.4-1-1V9"/><path d="M12 12v3"/>',
      "x": '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>',
      "sun": '<circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/>',
      "moon": '<path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/>',
      "check": '<path d="M20 6 9 17l-5-5"/>',
      "arrow-left-right": '<path d="M8 3 4 7l4 4"/><path d="M4 7h16"/><path d="m16 21 4-4-4-4"/><path d="M20 17H4"/>',
      "circle-check": '<circle cx="12" cy="12" r="10"/><path d="m9 12 2 2 4-4"/>',
      "circle-alert": '<circle cx="12" cy="12" r="10"/><line x1="12" x2="12" y1="8" y2="12"/><line x1="12" x2="12.01" y1="16" y2="16"/>',
      "refresh-cw": '<path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16"/><path d="M8 16H3v5"/>',
      "rotate-ccw": '<path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/>',
      "maximize-2": '<path d="M15 3h6v6"/><path d="m21 3-7 7"/><path d="m3 21 7-7"/><path d="M9 21H3v-6"/>',
      "minimize-2": '<path d="m14 10 7-7"/><path d="M20 10h-6V4"/><path d="m3 21 7-7"/><path d="M4 14h6v6"/>',
      "chevron-right": '<path d="m9 18 6-6-6-6"/>',
      "chevron-left": '<path d="m15 18-6-6 6-6"/>',
      "chevron-down": '<path d="m6 9 6 6 6-6"/>',
      "ellipsis": '<circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/><circle cx="5" cy="12" r="1"/>',
      "triangle-alert": '<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3"/><path d="M12 9v4"/><path d="M12 17h.01"/>',
      "inbox": '<polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/>',
      "workflow": '<rect width="8" height="8" x="3" y="3" rx="2"/><path d="M7 11v4a2 2 0 0 0 2 2h4"/><rect width="8" height="8" x="13" y="13" rx="2"/>',
      "layers": '<path d="M12.83 2.18a2 2 0 0 0-1.66 0L2.6 6.08a1 1 0 0 0 0 1.83l8.58 3.91a2 2 0 0 0 1.66 0l8.58-3.9a1 1 0 0 0 0-1.83z"/><path d="M2 12a1 1 0 0 0 .58.91l8.6 3.91a2 2 0 0 0 1.65 0l8.58-3.9A1 1 0 0 0 22 12"/><path d="M2 17a1 1 0 0 0 .58.91l8.6 3.91a2 2 0 0 0 1.65 0l8.58-3.9A1 1 0 0 0 22 17"/>',
      "external-link": '<path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>',
      "circle-x": '<circle cx="12" cy="12" r="10"/><path d="m15 9-6 6"/><path d="m9 9 6 6"/>',
      "laptop": '<path d="M18 5a2 2 0 0 1 2 2v8.526a2 2 0 0 0 .212.897l1.068 2.127a1 1 0 0 1-.9 1.45H3.62a1 1 0 0 1-.9-1.45l1.068-2.127A2 2 0 0 0 4 15.526V7a2 2 0 0 1 2-2z"/><path d="M20.054 15.987H3.946"/>',
      "cloud": '<path d="M17.5 19H9a7 7 0 1 1 6.71-9h1.79a4.5 4.5 0 1 1 0 9Z"/>',
      "copy": '<rect width="14" height="14" x="8" y="8" rx="2" ry="2"/><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/>',
      "database": '<ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M3 5V19A9 3 0 0 0 21 19V5"/><path d="M3 12A9 3 0 0 0 21 12"/>',
      "cpu": '<path d="M12 20v2"/><path d="M12 2v2"/><path d="M17 20v2"/><path d="M17 2v2"/><path d="M2 12h2"/><path d="M2 17h2"/><path d="M2 7h2"/><path d="M20 12h2"/><path d="M20 17h2"/><path d="M20 7h2"/><path d="M7 20v2"/><path d="M7 2v2"/><rect x="4" y="4" width="16" height="16" rx="2"/><rect x="8" y="8" width="8" height="8" rx="1"/>',
      "braces": '<path d="M8 3H7a2 2 0 0 0-2 2v5a2 2 0 0 1-2 2 2 2 0 0 1 2 2v5c0 1.1.9 2 2 2h1"/><path d="M16 21h1a2 2 0 0 0 2-2v-5c0-1.1.9-2 2-2a2 2 0 0 1-2-2V5a2 2 0 0 0-2-2h-1"/>',
      "file-search": '<path d="M6 22a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h8a2.4 2.4 0 0 1 1.704.706l3.588 3.588A2.4 2.4 0 0 1 20 8v12a2 2 0 0 1-2 2z"/><path d="M14 2v5a1 1 0 0 0 1 1h5"/><circle cx="11.5" cy="14.5" r="2.5"/><path d="M13.3 16.3 15 18"/>',
      "chart-column": '<path d="M3 3v16a2 2 0 0 0 2 2h16"/><path d="M18 17V9"/><path d="M13 17V5"/><path d="M8 17v-3"/>',
      "file": '<path d="M6 22a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h8a2.4 2.4 0 0 1 1.704.706l3.588 3.588A2.4 2.4 0 0 1 20 8v12a2 2 0 0 1-2 2z"/><path d="M14 2v5a1 1 0 0 0 1 1h5"/>',
      "scroll-text": '<path d="M15 12h-5"/><path d="M15 8h-5"/><path d="M19 17V5a2 2 0 0 0-2-2H4"/><path d="M8 21h12a2 2 0 0 0 2-2v-1a1 1 0 0 0-1-1H11a1 1 0 0 0-1 1v1a2 2 0 1 1-4 0V5a2 2 0 1 0-4 0v2a1 1 0 0 0 1 1h3"/>',
      "code-xml": '<path d="m18 16 4-4-4-4"/><path d="m6 8-4 4 4 4"/><path d="m14.5 4-5 16"/>',
      "shapes": '<path d="M8.3 10a.7.7 0 0 1-.626-1.079L11.4 3a.7.7 0 0 1 1.198-.043L16.3 8.9a.7.7 0 0 1-.572 1.1Z"/><rect x="3" y="14" width="7" height="7" rx="1"/><circle cx="17.5" cy="17.5" r="3.5"/>',
      "arrow-up": '<path d="m5 12 7-7 7 7"/><path d="M12 19V5"/>',
      "arrow-down": '<path d="M12 5v14"/><path d="m19 12-7 7-7-7"/>',
      "arrow-right": '<path d="M5 12h14"/><path d="m12 5 7 7-7 7"/>',
      "minus": '<path d="M5 12h14"/>',
      "loader-circle": '<path d="M21 12a9 9 0 1 1-6.219-8.56"/>',
      "circle-dashed": '<path d="M10.1 2.182a10 10 0 0 1 3.8 0"/><path d="M13.9 21.818a10 10 0 0 1-3.8 0"/><path d="M17.609 3.721a10 10 0 0 1 2.69 2.7"/><path d="M2.182 13.9a10 10 0 0 1 0-3.8"/><path d="M20.279 17.609a10 10 0 0 1-2.7 2.69"/><path d="M21.818 10.1a10 10 0 0 1 0 3.8"/><path d="M3.721 6.391a10 10 0 0 1 2.7-2.69"/><path d="M6.391 20.279a10 10 0 0 1-2.69-2.7"/>',
      "hourglass": '<path d="M5 22h14"/><path d="M5 2h14"/><path d="M17 22v-4.172a2 2 0 0 0-.586-1.414L12 12l-4.414 4.414A2 2 0 0 0 7 17.828V22"/><path d="M7 2v4.172a2 2 0 0 0 .586 1.414L12 12l4.414-4.414A2 2 0 0 0 17 6.172V2"/>',
      "archive": '<rect width="20" height="5" x="2" y="3" rx="1"/><path d="M4 8v11a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8"/><path d="M10 12h4"/>',
      "skip-forward": '<path d="M21 4v16"/><path d="M6.029 4.285A2 2 0 0 0 3 6v12a2 2 0 0 0 3.029 1.715l9.997-5.998a2 2 0 0 0 .003-3.432z"/>',
      "circle-stop": '<circle cx="12" cy="12" r="10"/><rect x="9" y="9" width="6" height="6" rx="1"/>',
      "circle-pause": '<circle cx="12" cy="12" r="10"/><line x1="10" x2="10" y1="15" y2="9"/><line x1="14" x2="14" y1="15" y2="9"/>',
      "timer": '<line x1="10" x2="14" y1="2" y2="2"/><line x1="12" x2="15" y1="14" y2="11"/><circle cx="12" cy="14" r="8"/>',
      "message-square": '<path d="M22 17a2 2 0 0 1-2 2H6.828a2 2 0 0 0-1.414.586l-2.202 2.202A.71.71 0 0 1 2 21.286V5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2z"/>',
      "lock": '<rect width="18" height="11" x="3" y="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>',
      "box": '<path d="M21 8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16Z"/><path d="m3.3 7 8.7 5 8.7-5"/><path d="M12 22V12"/>',
      "info": '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4"/><path d="M12 8h.01"/>',
      "plug": '<path d="M12 22v-5"/><path d="M15 8V2"/><path d="M17 8a1 1 0 0 1 1 1v4a4 4 0 0 1-4 4h-4a4 4 0 0 1-4-4V9a1 1 0 0 1 1-1z"/><path d="M9 8V2"/>',
      "zoom-in": '<circle cx="11" cy="11" r="8"/><line x1="21" x2="16.65" y1="21" y2="16.65"/><line x1="11" x2="11" y1="8" y2="14"/><line x1="8" x2="14" y1="11" y2="11"/>',
      "zoom-out": '<circle cx="11" cy="11" r="8"/><line x1="21" x2="16.65" y1="21" y2="16.65"/><line x1="8" x2="14" y1="11" y2="11"/>',
      "history": '<path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M12 7v5l4 2"/>',
      "clock": '<circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/>'
    };
  const BRAND = {
    kitaru: {
      lockupBox: "0 0 1107.11 249.425",
      lockup: "<path d=\"M 751.8 124.2C 760.7 124.2 768 118.2 768 108.2C 768 102.5 765.4 98.3 759.9 95.4C 763.2 92.9 768.5 91 774.4 90V 73.7C 755.8 75.9 733.8 83.9 733.8 105.1C 733.8 116.3 739.8 124.2 751.8 124.2L 751.8 124.2Z\"/><path d=\"M 706.8 94.1C 707.2 92.7 715.7 79.2 715.7 79.2H 677.5V 32.7H 649.4V 79.2C 649.4 79.2 640.9 79.1 626.3 79.2V 94.1H 649.3V 184.9C 649.3 197.9 650.3 203.2 652.9 207.3C 656.6 213.3 665 216.5 677.8 216.5C 686.8 216.5 703.6 215.2 711.6 210C 708.6 203.5 707.1 198.4 705.3 192.2C 705.3 192.2 699.1 196.4 691.4 196.7C 682.4 197 677.5 195.8 677.5 186.2V 94.1H 706.8V 94.1Z\"/><path d=\"M 900.5 78.3H 851.6L 857.6 93.5H 868.8C 871.4 93.5 875.1 94.8 875.1 100.3V 187.1C 875.1 195.4 870.1 197 867.5 197H 846.4C 841.2 197 838.6 196.4 838.6 189V 108.3C 838.6 83.9 815.8 75.1 794.6 73.3V 91.2C 803.9 94.1 811.1 101.1 811.1 114V 126.3C 795.5 128.4 781.9 131.5 767.2 136.5C 745.2 144.1 725.9 156.4 725.9 181.5C 725.9 206.5 744.2 217.5 766.7 217.5C 783 217.5 802.9 210.8 811.1 195.3V 207C 811.1 210.3 813.7 212.9 817 212.9H 935.2V 197H 911.2C 906.2 197 903.3 194.4 903.3 187.1V 143.5C 903.3 122.4 927.6 94 949.7 94V 78.6C 938.4 78.6 910.4 81.2 900.5 98.7V 78.3ZM 811.1 162.2C 810.1 182.4 793.8 196.3 773.5 196.3C 762.5 196.3 755.5 187.5 755.5 176.5C 755.5 150.6 803.4 142.3 811.1 142.2V 162.2Z\"/><path d=\"M 1004.3 190.5C 1000 186.8 997.9 180.6 997.9 172.1V 106C 997.9 99.3 1003.3 94.1 1009.9 94.1H 1020.5V 78.7H 969.9V 105.6C 969.9 105.7 969.9 105.9 969.9 106V 172.7C 969.9 187.8 974 198.8 982.1 205.5C 990.2 212.4 1000.5 215.9 1012.8 215.9C 1022.6 215.9 1030.6 214.2 1037.5 210.9V 192.8C 1032.6 195.3 1027.4 196.5 1022.1 196.5C 1016.7 196.5 1008.7 194.5 1004.3 190.5L 1004.3 190.5Z\"/><path d=\"M 1094.7 94.1H 1107.1V 78.7H 1032.3V 94.1H 1045.7C 1052.3 94.1 1057.6 99.4 1057.6 106C 1057.6 127.3 1057.6 193.2 1057.6 212.5V 213.8H 1104.7V 198.4H 1094.7C 1088.1 198.4 1082.8 193 1082.8 186.5V 106C 1082.8 99.3 1088.1 94.1 1094.7 94.1V 94.1Z\"/><path d=\"M 416.7 187.5V 143.3L 441.5 121.3H 441.5L 463.8 101.8L 463.8 101.7C 507.4 62.5 518.4 49.4 526.2 49.4H 543.5V 31.9H 462.7V 49.4H 481.5C 484.7 49.4 486.2 51.5 486.2 53.9C 486.2 59.4 461.1 78.2 416.7 120.5V 58.8C 416.7 51.8 420.4 49.4 426.9 49.4H 446.2V 31.9H 358.1V 49.4H 377.2C 382.5 49.4 386.4 53.9 386.4 59.1V 189.5C 386.4 192.9 381.4 195.6 378.6 195.6H 358.7V 213.1H 446.2V 195.6H 424.8C 420.4 195.6 416.7 191.9 416.7 187.5H 416.7Z\"/><path d=\"M 601.6 184.5V 78H 554.5V 93.4H 564.5C 571.1 93.4 576.5 98.7 576.5 105.3V 184.5C 576.5 191.1 571.1 196.4 564.5 196.4H 552.1V 196.3C 545.6 196.3 533.8 196.1 528.1 188.2L 476.8 119.3L 454.7 138.7L 486.2 180.4C 488.3 183 491.5 187.5 491.5 191.1C 491.5 193.5 488.9 195.6 486.8 195.6H 468.2V 213.1H 626.9V 196.4H 613.5C 606.9 196.4 601.6 191 601.6 184.5Z\"/><path d=\"M 127.9 160.6C 129 160.6 130.2 160.3 131.2 159.9L 249 103.5C 255.2 100.5 259.3 94.1 259.3 87.2V 71C 259.3 64 255.4 57.8 249.1 54.8L 138.8 2C 133 -0.7 126.4 -0.7 120.7 2L 10.3 54.8C 4.1 57.7 0 64.1 0 71.1V 87.3C 0 94.3 3.9 100.5 10.2 103.5L 55.7 125.2C 55.7 125.2 22.2 141.3 11 146.6C 4.1 149.9 0 155.7 0 163.2V 178.4C 0 185.4 3.9 191.6 10.2 194.6L 120.5 247.3C 123.4 248.7 126.5 249.4 129.6 249.4C 132.7 249.4 135.8 248.7 138.7 247.3L 249.1 194.6C 255.3 191.6 259.4 185.2 259.4 178.3V 162.1C 259.4 155.1 255.5 148.9 249.2 145.9L 224.8 134.3L 207.1 142.9L 242.5 159.8C 243.4 160.3 244 161.2 244 162.2V 178.4C 244 179.4 243.4 180.4 242.5 180.8L 132.2 233.5C 130.6 234.2 128.9 234.2 127.3 233.5L 17 180.8C 16.1 180.3 15.5 179.4 15.5 178.4V 163.2C 15.5 161.7 16.7 160.6 18.1 160.6C 18.1 160.6 100.5 160.6 127.9 160.6H 127.9ZM 15.4 87.2V 71C 15.4 70 16 69.1 16.9 68.6L 127.3 15.9C 128.9 15.2 130.6 15.2 132.2 15.9L 242.5 68.6C 243.4 69.1 244 70 244 71V 87.2C 244 88.2 243.4 89.2 242.5 89.6L 132.2 142.3C 130.6 143 128.9 143 127.3 142.3L 16.9 89.6C 16 89.1 15.4 88.2 15.4 87.2Z\"/>",
      markBox: "0 0 343.482 330.273",
      mark: "M169.358 212.689C170.814 212.689 172.403 212.292 173.727 211.763L329.711 137.081C337.92 133.109 343.349 124.634 343.349 115.498V94.0472C343.349 84.7782 338.185 76.5682 329.843 72.5962L183.791 2.6814C176.111 -0.8938 167.371 -0.8938 159.824 2.6814L13.6386 72.5962C5.4289 76.4362 0 84.9102 0 94.1792V115.63C0 124.899 5.1641 133.109 13.5062 137.081L73.7617 165.837C73.7617 165.837 29.3387 187.042 14.5313 194.111C5.4403 198.45 0 206.201 0 216.132V236.259C0 245.528 5.1641 253.738 13.5062 257.71L159.559 327.492C163.399 329.346 167.504 330.273 171.609 330.273C175.713 330.273 179.818 329.346 183.658 327.492L329.843 257.71C338.053 253.738 343.482 245.263 343.482 236.127V214.676C343.482 205.407 338.318 197.197 329.975 193.225L297.666 177.865L274.229 189.252L321.104 211.63C322.295 212.292 323.09 213.484 323.09 214.808V236.259C323.09 237.583 322.295 238.907 321.104 239.437L175.051 309.219C172.933 310.146 170.682 310.146 168.563 309.219L22.5107 239.437C21.3187 238.775 20.5237 237.583 20.5237 236.259V216.132C20.5237 214.146 22.1127 212.689 23.9667 212.689C23.9667 212.689 133.01 212.689 169.358 212.689ZM20.3917 115.498V94.0472C20.3917 92.7232 21.1857 91.5312 22.3777 90.8692L168.563 21.0872C170.682 20.1602 172.933 20.1602 175.051 21.0872L321.104 90.8692C322.295 91.5312 323.09 92.7232 323.09 94.0472V115.498C323.09 116.822 322.295 118.146 321.104 118.676L175.051 188.458C172.933 189.385 170.682 189.385 168.563 188.458L22.3777 118.676C21.1857 118.014 20.3917 116.822 20.3917 115.498Z"
    },
    zenml: {
      lockupBox: "93 92 1174 251",
      lockup: "<path d=\"M 784.2,280.3c 0 -21.4 0 -87.8 0 -107.2v -1.3h -47.4v 15.5h 10.1c 6.6,0,12,5.4,12,12v 81c 0,6.7 -5.4,12 -12,12h -12.5v 15.5h 75.3v -15.5h -13.5c -6.6,0 -12 -5.4 -12 -12Z\"/><path d=\"M 473.1,153c 0.8 -6.5,6.3 -11.4,12.8 -11.4h 54.6l 12.7 -16.9h -101.8v 70.3h 16.7s 4 -34.2,5 -42Z\"/><path d=\"M 574.8,280.3c -0.7,6.1 -5.8,10.6 -11.9,10.6h -59.8l -12.7,16.9h 106.2v -69.4h -16.7s -4.2,34.2 -5.1,41.9Z\"/><polygon points=\"445.5 293 445.5 307.7 469.8 307.7 485.7 287.1 597.5 139.8 597.8 139.5 597.8 124.8 573.5 124.8 445.5 293\"/><polygon points=\"573.5 124.8 573.5 124.8 573.6 124.7 573.5 124.8\"/><path d=\"M 935,125.5l -0.3 -0.8h -54.8v 15.5h 23.1c 4.7,0,9,2.8,10.9,7l 73.2,160.6h 17.9l 5.9 -13.6 -75.9 -168.7Z\"/><path d=\"M 1250,238.4s -4.2,34.2 -5.1,41.9c -0.7,6.1 -5.8,10.6 -11.9,10.6h -49.3v 16.9h 83v -69.4h -16.7Z\"/><path d=\"M 1207.6,124.7l -140.6 0.1 -55.6,125.4,9.8,21.5,47.2 -106.6v 115.2c 0,6.7 -5.4,12 -12,12h -16.5v 15.5h 123.2l 0.5 -155.7c 0 -6.7,5.4 -12,12 -12h 32v -15.4ZM 1134.4,280.3c 0,6.6 -5.4,11.9 -12,11.9h -14.1c -6.1 -0.5 -11 -5.7 -11 -11.9l 0 -128.1c 0 -6.7,5.4 -12,12 -12,3.4 0,10.2 -0.1,13.6,0,6.4 0.1,11.5,5.5,11.5,12v 128.1Z\"/><path d=\"M 718.7,255.4c -0.8,5.3 -2.8,10.7 -5.7,16 -2.9,5.1 -7.2,9.5 -12.7,13 -5.6,3.4 -12.9,5.1 -21.7,5.1 -13.4,0 -24.2 -4.6 -32 -13.6 -7.8 -9 -11.7 -21.6 -11.8 -37.5h 99.9v -6l -0.1 -0.3c 0 -12.3 -2.3 -23.3 -7 -32.6 -4.7 -9.5 -11.8 -17 -21.1 -22.2 -7.2 -4.2 -15.8 -6.8 -25.7 -7.7v 15.6c 4 0.8,7.6,2.2,10.7,4.4,5,3.4,8.9,8.2,11.4,14.2,2.4,5.6,3.8,12.1,4.1,19.1h -71.3c 0.8 -5.7,2 -10.8,3.7 -15.1,3.2 -7.8,7.8 -13.7,13.5 -17.4,2.3 -1.6,4.9 -2.9,7.5 -3.8v -16.4c -8,1.2 -15.4,3.7 -22,7.5 -9.8,5.4 -17.7,13.5 -23.4,24.1 -5.5,10.4 -8.3,23.2 -8.3,38.2s 2.8,27.5,8.3,37.9c 5.7,10.4,13.6,18.5,23.4,24,10,5.5,21.5,8.4,34.4,8.4s 19.1 -1.5,26.6 -4.6c 7.5 -3.2,13.8 -7.5,18.6 -12.7,5 -5.2,8.9 -11.1,11.6 -17.6,2.7 -6.6,4.1 -13.3,4.3 -19.8v -1.3h -15l -0.2,1.1Z\"/><path d=\"M 923.2,280.3v -67.4h 0.1l -17.9 -39.2v 106.6c 0,6.7 -5.4,12 -12,12h -10.4c -5.9 -0.7 -10.5 -5.9 -10.5 -12v -67.2c 0 -15.2 -4.1 -26.2 -12.3 -33 -8.1 -6.9 -18.5 -10.4 -30.9 -10.4 -9.8,0 -17.9,1.7 -24.8,5v 18.2c 4.9 -2.5,10.1 -3.7,15.5 -3.7s 13.5,2,17.9,6c 4.3,3.8,6.4,10,6.4,18.6v 66.5c 0,6.7 -5.4,12 -12,12h -10.7v 15.5h 130.1v -15.5h -16.5c -6.6,0 -12 -5.4 -12 -12Z\"/><path d=\"M 221.2,253.4c 1.1 0,2.3 -0.3,3.3 -0.7l 117.8 -56.4c 6.2 -3,10.3 -9.4,10.3 -16.3v -16.2c 0 -7 -3.9 -13.2 -10.2 -16.2l -110.3 -52.8c -5.8 -2.7 -12.4 -2.7 -18.1,0h 0l -110.4,52.8c -6.2,2.9 -10.3,9.3 -10.3,16.3v 16.2c 0,7,3.9,13.2,10.2,16.2l 45.5,21.7s -33.5,16 -44.7,21.4c -6.9,3.3 -11,9.1 -11,16.6v 15.2c 0,7,3.9,13.2,10.2,16.2l 110.3,52.7c 2.9,1.4,6,2.1,9.1,2.1,3.1,0,6.2 -0.7,9.1 -2.1l 110.4 -52.7c 6.2 -3,10.3 -9.4,10.3 -16.3v -16.2c 0 -7 -3.9 -13.2 -10.2 -16.2l -24.4 -11.6 -17.7,8.6,35.4,16.9c 0.9 0.5,1.5,1.4,1.5,2.4v 16.2c 0,1 -0.6,2 -1.5,2.4l -110.3,52.7c -1.6 0.7 -3.3 0.7 -4.9,0l -110.3 -52.7c -0.9 -0.5 -1.5 -1.4 -1.5 -2.4v -15.2c 0 -1.5,1.2 -2.6,2.6 -2.6,0,0,82.3 0,109.8 0ZM 108.7,180v -16.2c 0 -1 0.6 -1.9,1.5 -2.4l 110.4 -52.7c 1.6 -0.7,3.3 -0.7,4.9,0l 110.3,52.7c 0.9 0.5,1.5,1.4,1.5,2.4v 16.2c 0,1 -0.6,2 -1.5,2.4l -110.3,52.7c -1.6 0.7 -3.3 0.7 -4.9,0l -110.4 -52.7c -0.9 -0.5 -1.5 -1.4 -1.5 -2.4Z\"/>",
      markBox: "93 92 260 251",
      mark: "M221.2,253.41c1.1,0,2.3-.3,3.3-.7l117.8-56.4c6.2-3,10.3-9.4,10.3-16.3v-16.2c0-7-3.9-13.2-10.2-16.2l-110.3-52.8c-5.8-2.7-12.4-2.7-18.1,0l-110.4,52.8c-6.2,2.9-10.3,9.3-10.3,16.3v16.2c0,7,3.9,13.2,10.2,16.2l45.51,21.72s-33.55,16.01-44.730,21.35c-6.87,3.28-10.97,9.13-10.97,16.63v15.2c0,7,3.9,13.2,10.2,16.2l110.3,52.7c2.9,1.4,6,2.1,9.1,2.1,3.1,0,6.2-.7,9.1-2.1l110.4-52.7c6.2-3,10.3-9.4,10.3-16.3v-16.2c0-7-3.9-13.2-10.2-16.2l-24.4-11.6-17.7,8.6,35.4,16.9c.9.5,1.5,1.4,1.5,2.4v16.2c0,1-.6,2-1.5,2.4l-110.3,52.7c-1.6.7-3.3.7-4.9,0l-110.3-52.7c-.9-.5-1.5-1.4-1.5-2.4v-15.2c0-1.5,1.2-2.6,2.6-2.6,0,0,82.35,0,109.8,0ZM108.7,180.01v-16.2c0-1,.6-1.9,1.5-2.4l110.4-52.7c1.6-.7,3.3-.7,4.9,0l110.3,52.7c.9.5,1.5,1.4,1.5,2.4v16.2c0,1-.6,2-1.5,2.4l-110.3,52.7c-1.6.7-3.3.7-4.9,0l-110.4-52.7c-.9-.5-1.5-1.4-1.5-2.4Z"
    }
  };
  const STATUS_GLYPH = {
    completed: "circle-check", failed: "circle-alert", running: "loader-circle", initializing: "circle-dashed",
    queued: "hourglass", cached: "archive", skipped: "skip-forward", stopped: "circle-stop", paused: "circle-pause",
  };
  const ARTIFACT_GLYPH = {
    data: "database", model: "cpu", schema: "braces", analysis: "file-search",
    statistics: "chart-column", service: "server", other: "file", unknown: "file",
  };

  const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const attrs = (o) => Object.entries(o || {}).filter(([, v]) => v != null && v !== false).map(([k, v]) => (v === true ? ` ${k}` : ` ${k}="${esc(v)}"`)).join("");

  /* ── Markup ── */

  /** SVG string for a Lucide icon. `extra` adds attributes (class, data-*, role, aria-label). */
  function icon(name, size = 16, extra = {}) {
    const body = ICONS[name];
    if (body == null) throw new Error(`mcp-kit: unknown icon "${name}"`);
    const cls = ["mcp-icon", extra.class].filter(Boolean).join(" ");
    const a = { "aria-hidden": extra.role ? null : "true", ...extra, class: cls };
    return `<svg viewBox="0 0 24 24" width="${size}" height="${size}"${attrs(a)}>${body}</svg>`;
  }

  /** McpStatusMark: tone "status" (lists, cells) or "tile" (DAG step, timeline row). */
  function statusMark(status, size = 14, tone = "status", label) {
    const name = STATUS_GLYPH[status] || "circle-dashed";
    const extra = { class: "mcp-status-mark", "data-status": status, "data-tone": tone };
    if (label) Object.assign(extra, { role: "img", "aria-label": label });
    return icon(name, size, extra);
  }

  /** McpArtifactTypeMark glyph for an artifact type. */
  function artifactGlyph(type) { return ARTIFACT_GLYPH[type] || "file"; }

  /** McpBrandMark svg. variant "lockup" (20 tall, wordmark) or "mark" (glyph only). */
  function brand(name, variant = "lockup", height = 20) {
    const b = BRAND[name];
    if (!b) throw new Error(`mcp-kit: unknown brand "${name}"`);
    if (variant === "mark") return `<svg viewBox="${b.markBox}" aria-hidden="true"><path d="${b.mark}"/></svg>`;
    const [, , w, h] = b.lockupBox.split(" ").map(Number);
    return `<svg viewBox="${b.lockupBox}" height="${height}" width="${Math.round((height * w) / h)}" aria-hidden="true">${b.lockup}</svg>`;
  }

  /** Tiny element builder: el("button", { class: "mcp-button", "data-size": "sm", onclick }, "Retry"). */
  function el(tag, props = {}, ...children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) {
      if (v == null || v === false) continue;
      if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
      else if (k === "html") node.innerHTML = v;
      else if (k === "style" && typeof v === "object") Object.assign(node.style, v);
      else node.setAttribute(k, v === true ? "" : v);
    }
    for (const c of children.flat()) if (c != null && c !== false) node.append(c instanceof Node ? c : String(c));
    return node;
  }

  /* ── Theme and host context ── */

  let hostTheme = null;
  const media = typeof window.matchMedia === "function" ? window.matchMedia("(prefers-color-scheme: dark)") : null;

  /** Set data-theme on <html> and every .mcp-app. Unknown values fall back to the OS preference. */
  function applyTheme(theme) {
    const t = theme === "dark" || theme === "light" ? theme : media && media.matches ? "dark" : "light";
    document.documentElement.dataset.theme = t;
    document.querySelectorAll(".mcp-app").forEach((n) => { if (!n.hasAttribute("data-theme-lock")) n.dataset.theme = t; });
    return t;
  }
  if (media) media.addEventListener("change", () => { if (!hostTheme) applyTheme(null); });

  /** Apply the theme and display mode from `ui/initialize` `hostContext` or a host-context-changed
   *  notification (partial). Never copies `styles.variables` or host fonts: the views are brand-styled. */
  function applyHostContext(ctx) {
    if (!ctx) return;
    if (ctx.theme === "light" || ctx.theme === "dark") { hostTheme = ctx.theme; applyTheme(ctx.theme); }
    if (ctx.displayMode) document.querySelectorAll(".mcp-app").forEach((n) => { n.dataset.displayMode = ctx.displayMode; });
  }

  /* ── Size reporting ── */

  /** Report the app root's height whenever it changes (ResizeObserver + rAF coalescing).
   *  `send(height)` posts it: Kitaru `h => notify("ui/notifications/size-changed", { height: h })`,
   *  ZenML `h => app.sendSizeChanged({ height: h })` (only when the SDK's autoResize is off).
   *  Returns { report, disconnect }; call report() after every render (off-screen frames never fire RO). */
  function reportSize(root, send) {
    let last = -1, queued = false;
    // A fullscreen frame is sized by the host, so the content height is not a request.
    const measure = () => {
      queued = false;
      if (root.closest('[data-display-mode="fullscreen"]')) { last = -1; return; }
      const h = Math.ceil(root.getBoundingClientRect().height);
      if (h !== last) { last = h; send(h); }
    };
    // Observer callbacks coalesce into one frame; an offscreen frame may never paint, so a
    // timer backs the frame up.
    const queue = () => {
      if (queued) return;
      queued = true;
      requestAnimationFrame(() => { if (queued) measure(); });
      setTimeout(() => { if (queued) measure(); }, 100);
    };
    const ro = new ResizeObserver(queue);
    ro.observe(root);
    measure();
    return { report: measure, disconnect: () => ro.disconnect() };
  }

  /* ── Host links ── */

  /** `url` as an absolute http(s) URL, or null for anything else (relative, javascript:, data:, or credentials). */
  function httpUrl(url) {
    if (typeof url !== "string" || !url) return null;
    try {
      const u = new URL(url);
      if (u.protocol !== "https:" && u.protocol !== "http:") return null;
      if (u.username || u.password) return null;
      return u.href;
    } catch { return null; }
  }
  /** Open a URL through the host (`ui/open-link`); never window.open in an app frame.
   *  `opener(url)`: Kitaru `u => request("ui/open-link", { url: u })`, ZenML `u => app.openLink({ url: u })`.
   *  Standalone demo pages may pass `null` to fall back to a new tab. Anything but http(s) is dropped. */
  function openLink(url, opener) {
    url = httpUrl(url);
    if (!url) return Promise.resolve();
    if (opener) return Promise.resolve(opener(url)).catch(() => {});
    window.open(url, "_blank", "noopener");
    return Promise.resolve();
  }
  /** Route clicks on links (the lockup, external links) through openLink. */
  function bindLinks(scope, opener) {
    scope.addEventListener("click", (e) => {
      const a = e.target.closest("a[href]");
      if (!a || !scope.contains(a)) return;
      e.preventDefault();
      openLink(a.href, opener);
    });
  }

  /* ── Shared capability context envelope ── */

  const CONTEXT_KEYS = [
    "is_pro", "server_version", "features", "access_level", "can_write",
    "hosted", "multi_workspace", "dashboard_url", "brand_url", "server_read_only",
  ];
  /** Read and normalize the shared `context` object from a tool result (`structuredContent.context`),
   *  an envelope (`{ context }`), or a direct context object. Returns null when none is present. */
  function readContext(source) {
    let raw = source?.structuredContent?.context ?? source?.context ?? null;
    if (
      raw == null &&
      source &&
      typeof source === "object" &&
      !Array.isArray(source) &&
      CONTEXT_KEYS.some((key) => Object.prototype.hasOwnProperty.call(source, key))
    ) {
      raw = source;
    }
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
    const features = Array.isArray(raw.features)
      ? raw.features.filter((f) => typeof f === "string" && f)
      : raw.features === null
        ? null
        : [];
    const accessLevel =
      raw.access_level === "read" || raw.access_level === "write" || raw.access_level === "full"
        ? raw.access_level
        : null;
    const canWrite =
      typeof raw.can_write === "boolean"
        ? raw.can_write
        : accessLevel != null
          ? accessLevel !== "read"
          : null;
    const normalized = {
      is_pro: typeof raw.is_pro === "boolean" ? raw.is_pro : null,
      server_version: typeof raw.server_version === "string" && raw.server_version ? raw.server_version : null,
      features,
      access_level: accessLevel,
      can_write: canWrite,
      hosted: typeof raw.hosted === "boolean" ? raw.hosted : null,
      multi_workspace: typeof raw.multi_workspace === "boolean" ? raw.multi_workspace : null,
      dashboard_url: httpUrl(raw.dashboard_url),
      brand_url: httpUrl(raw.brand_url),
    };
    if (raw.server_read_only === true) normalized.server_read_only = true;
    return normalized;
  }
  /** True when the normalized context lists `feature`, or when a Pro server's features are unknown (`null`). */
  function hasFeature(ctx, feature) {
    if (!ctx || typeof feature !== "string" || !feature) return false;
    if (ctx.features === null) return ctx.is_pro === true;
    return Array.isArray(ctx.features) && ctx.features.includes(feature);
  }
  /** Bind or clear the link on a `.mcp-brand-mark` lockup from `context.brand_url` (or a URL string).
   *  Links out only when a valid http(s) URL is provided; renders an unlinked brand mark otherwise. */
  function applyBrand(node, ctx, { label, linkedLabel } = {}) {
    if (!node) return null;
    const url = httpUrl(typeof ctx === "string" ? ctx : ctx?.brand_url);
    const brandName = node.dataset?.brand === "kitaru" ? "Kitaru" : "ZenML";
    const baseLabel = label || brandName;
    if (url) {
      node.setAttribute("href", url);
      node.removeAttribute("role");
      let proLabel = baseLabel;
      if (ctx?.is_pro && brandName === "ZenML") {
        proLabel = new URL(url).hostname === "cloud.zenml.io" ? "ZenML Cloud" : "ZenML Pro";
      }
      node.setAttribute("aria-label", linkedLabel || proLabel);
    } else {
      node.removeAttribute("href");
      node.setAttribute("role", "img");
      node.setAttribute("aria-label", baseLabel);
    }
    return url;
  }

  /* ── Demo pages ── */

  /** Demo pages only (?demo=1): prepend to `actions` a "Preview" tag whose tooltip is `note`, and
   *  a light/dark switch. */
  function demoControls(actions, note = "Sample data: this view is not connected to a server.") {
    const wrap = el("div", { class: "mcp-demo-controls" });
    const paint = () => {
      const now = document.documentElement.dataset.theme;
      wrap.innerHTML = `<span class="mcp-tag" tabindex="0" data-tooltip="${esc(note)}">Preview</span>`
        + ["light", "dark"].map((t) => `<button type="button" class="mcp-icon-button" data-size="xs" data-demo-theme="${t}" aria-pressed="${now === t}" aria-label="${t === "light" ? "Light" : "Dark"} preview">${icon(t === "light" ? "sun" : "moon", 12)}</button>`).join("");
    };
    wrap.addEventListener("click", (e) => {
      const b = e.target.closest("[data-demo-theme]");
      if (!b) return;
      applyTheme(b.dataset.demoTheme);
      paint();
      wrap.querySelector(`[data-demo-theme="${b.dataset.demoTheme}"]`)?.focus();
    });
    paint();
    actions.prepend(wrap);
    return wrap;
  }

  /* ── Live region ── */

  const announceSeq = new WeakMap();
  function announce(text, root = document) {
    let region = root.querySelector("[data-mcp-live]");
    if (!region) {
      region = el("div", { class: "sr-only", role: "status", "aria-live": "polite", "data-mcp-live": true });
      (root.querySelector(".mcp-app") || document.body).append(region);
    }
    // A newer message supersedes one still waiting for its frame.
    const seq = (announceSeq.get(region) ?? 0) + 1;
    announceSeq.set(region, seq);
    region.textContent = "";
    if (text) requestAnimationFrame(() => { if (announceSeq.get(region) === seq) region.textContent = text; });
  }

  /* ── Keyed in-place patching ── */

  const nodeKey = (n) => (n.nodeType === 1 ? n.getAttribute("data-key") : null);
  const sameKind = (a, b) => a.nodeType === b.nodeType && a.nodeName === b.nodeName && (a.nodeType !== 1 || nodeKey(a) != null || a.id === b.id);
  /** Patch `target`'s children to match `html` in place, so focus, scroll, open menus and CSS
   *  transitions survive a re-render. Children match by data-key, else by position and kind.
   *  data-morph-keep="attr …" names attributes the live node owns (menu state); data-morph-skip
   *  keeps the live node's children. A focused input keeps its value; a copy button that shows
   *  "Copied" (data-copied) takes the new attributes (what it copies) but keeps its feedback. */
  function morph(target, html) {
    // Without a DOM (a test host's stand-in page) there is nothing to reuse.
    if (typeof Node === "undefined" || !(target instanceof Node)) { target.innerHTML = html; return; }
    const tpl = document.createElement("template");
    tpl.innerHTML = html;
    patchChildren(target, tpl.content);
  }
  function patchChildren(from, to) {
    const keyed = new Map();
    for (const child of Array.from(from.childNodes)) { const k = nodeKey(child); if (k != null) keyed.set(k, child); }
    let cursor = from.firstChild;
    for (const next of Array.from(to.childNodes)) {
      const k = nodeKey(next);
      let match = null;
      if (k != null) {
        match = keyed.get(k) ?? null;
        keyed.delete(k);
        if (match && !sameKind(match, next)) match = null;
      } else if (cursor && nodeKey(cursor) == null && sameKind(cursor, next)) match = cursor;
      if (!match) { from.insertBefore(next, cursor); continue; }
      if (match === cursor) cursor = cursor.nextSibling;
      else from.insertBefore(match, cursor);
      patchNode(match, next);
    }
    while (cursor) { const after = cursor.nextSibling; cursor.remove(); cursor = after; }
  }
  function patchNode(live, next) {
    if (live.nodeType !== 1) { if (live.nodeValue !== next.nodeValue) live.nodeValue = next.nodeValue; return; }
    const copied = live.hasAttribute("data-copied");
    const keep = new Set(String(next.getAttribute("data-morph-keep") ?? "").split(" ").filter(Boolean));
    if (copied) { keep.add("data-copied"); keep.add("data-orig-html"); }
    if (live === document.activeElement) keep.add("value");
    for (const { name } of Array.from(live.attributes)) if (!keep.has(name) && !next.hasAttribute(name)) live.removeAttribute(name);
    for (const { name, value } of Array.from(next.attributes)) if (!keep.has(name) && live.getAttribute(name) !== value) live.setAttribute(name, value);
    if (live.tagName === "INPUT") {
      const value = next.getAttribute("value") ?? "";
      if (live !== document.activeElement && live.value !== value) live.value = value;
      return;
    }
    if (copied || live.tagName === "IFRAME" || live.tagName === "TEXTAREA") return;
    if (next.hasAttribute("data-morph-skip") && live.childNodes.length) return;
    patchChildren(live, next);
  }

  /* ── Keyed in-place lists ── */

  /** Update `parent`'s children to match `items`, reusing nodes by key so focus, scroll and CSS
   *  transitions survive. create(item) -> Element; update(node, item) mutates in place.
   *  Nodes carry data-key. Focus moves to the same key if the focused node was replaced. */
  function reconcile(parent, items, keyOf, create, update) {
    const active = document.activeElement;
    const activeKey = active && parent.contains(active) ? active.closest("[data-key]")?.dataset.key : null;
    const old = new Map();
    for (const child of Array.from(parent.children)) if (child.dataset.key != null) old.set(child.dataset.key, child);
    let cursor = parent.firstElementChild;
    while (cursor && cursor.dataset.key == null) cursor = cursor.nextElementSibling;   // keep unkeyed leading nodes (headers)
    for (const item of items) {
      const key = String(keyOf(item));
      let node = old.get(key);
      if (node) { old.delete(key); if (update) update(node, item); }
      else { node = create(item); node.dataset.key = key; }
      if (node !== cursor) parent.insertBefore(node, cursor);
      else cursor = cursor.nextElementSibling;
    }
    for (const node of old.values()) node.remove();
    if (activeKey != null && !parent.contains(document.activeElement)) {
      const back = parent.querySelector(`[data-key="${CSS.escape(activeKey)}"]`);
      (back?.matches("button, [tabindex], a, input") ? back : back?.querySelector("button, [tabindex], a, input"))?.focus({ preventScroll: true });
    }
  }

  /* ── Listbox menus ── */

  let listboxSeq = 0;
  /** Wire a select trigger to a listbox menu (McpSelectTrigger + McpSelectMenu, or the title picker
   *  button). Keyboard per §7.2: Enter/Space/↓ open on the selected option, ↑ opens on the last,
   *  ↑↓ Home End move, type-ahead, Enter/Space pick, Esc closes to the trigger, Tab closes.
   *  The menu must be an element with role="listbox" holding [role="option"] children.
   *  options: { onSelect(option), onOpen(), input } — onOpen may (re)fill the menu first; `input`
   *  (a search field, role="combobox") drives the open menu with ↑↓ Enter Esc through
   *  aria-activedescendant. Options re-rendered while open keep a valid highlight (give them
   *  stable ids). Returns { open, close, highlight, isOpen, dispose }; call dispose() before
   *  binding the same trigger, menu or input again. */
  function listbox(trigger, menu, options = {}) {
    const { onSelect, onOpen, input } = options;
    if (!menu.id) menu.id = `mcp-listbox-${++listboxSeq}`;
    // A button trigger keeps focus while the menu is open (select-only combobox), so the
    // active option is announced through the aria-activedescendant of whichever of the trigger
    // and the search input has focus.
    const owner = () => (input && document.activeElement === input ? input : trigger);
    if (trigger.tagName !== "INPUT") trigger.setAttribute("role", "combobox");
    trigger.setAttribute("aria-haspopup", "listbox");
    trigger.setAttribute("aria-controls", menu.id);
    trigger.setAttribute("aria-expanded", "false");
    menu.hidden = true;
    let typed = "", typedAt = 0;
    const opts = () => Array.from(menu.querySelectorAll('[role="option"]')).filter((o) => !o.hidden && o.getAttribute("aria-disabled") !== "true");
    const current = () => menu.querySelector("[data-highlighted]");
    function highlight(o, scroll = true) {
      menu.querySelectorAll("[data-highlighted]").forEach((n) => n.removeAttribute("data-highlighted"));
      if (!o) { trigger.removeAttribute("aria-activedescendant"); input?.removeAttribute("aria-activedescendant"); return; }
      if (!o.id) o.id = `${menu.id}-o${Array.from(menu.children).indexOf(o)}`;
      o.setAttribute("data-highlighted", "");
      if (isOpen()) {
        const by = owner();
        by.setAttribute("aria-activedescendant", o.id);
        (by === trigger ? input : trigger)?.removeAttribute("aria-activedescendant");
      }
      if (scroll) reveal(o);
    }
    // Scrolls the menu, never the page: scrollIntoView would also move the trigger.
    function reveal(o) {
      const m = menu.getBoundingClientRect(), r = o.getBoundingClientRect();
      if (r.top < m.top) menu.scrollTop -= m.top - r.top;
      else if (r.bottom > m.bottom) menu.scrollTop += r.bottom - m.bottom;
    }
    const isOpen = () => trigger.getAttribute("aria-expanded") === "true";
    function open(atEnd = false) {
      if (isOpen()) return;
      if (onOpen) onOpen();
      menu.hidden = false;
      menu.removeAttribute("data-state");
      trigger.setAttribute("aria-expanded", "true");
      trigger.setAttribute("data-state", "open");
      input?.setAttribute("aria-expanded", "true");
      // Size the menu first, so the highlighted option is revealed inside its final box.
      flip();
      const list = opts();
      highlight(atEnd ? list[list.length - 1] : menu.querySelector('[aria-selected="true"]') || list[0]);
      document.addEventListener("pointerdown", outside, true);
      window.addEventListener("resize", flip);
    }
    function close(focusTrigger = true) {
      if (!isOpen()) return;
      trigger.setAttribute("aria-expanded", "false");
      trigger.removeAttribute("data-state");
      input?.setAttribute("aria-expanded", "false");
      trigger.removeAttribute("aria-activedescendant");
      input?.removeAttribute("aria-activedescendant");
      document.removeEventListener("pointerdown", outside, true);
      window.removeEventListener("resize", flip);
      menu.setAttribute("data-state", "closing");
      const done = () => { if (menu.getAttribute("data-state") === "closing") { menu.hidden = true; menu.removeAttribute("data-state"); } };
      menu.addEventListener("animationend", done, { once: true });
      setTimeout(done, 120);
      if (focusTrigger) trigger.focus();
    }
    function pick(o) {
      if (!o || o.getAttribute("aria-disabled") === "true") return;
      menu.querySelectorAll('[aria-selected="true"]').forEach((n) => n.setAttribute("aria-selected", "false"));
      o.setAttribute("aria-selected", "true");
      close();
      if (onSelect) onSelect(o);
    }
    // Open on the side with more room (positioned wrapper: .mcp-select[data-float]) and cap the
    // menu height to what is visible there: the viewport, cut by the nearest ancestor that clips.
    // Runs on open, on resize, and when options change.
    function flip() {
      const wrap = menu.closest(".mcp-select[data-float]");
      if (!wrap || !isOpen()) return;
      let top = 0, bottom = window.innerHeight;
      for (let n = wrap.parentElement; n && n !== document.documentElement; n = n.parentElement) {
        const style = getComputedStyle(n);
        if (style.overflowY !== "visible" || style.overflowX !== "visible") {
          const r = n.getBoundingClientRect();
          top = Math.max(top, r.top); bottom = Math.min(bottom, r.bottom);
          break;
        }
      }
      const t = trigger.getBoundingClientRect(), gap = 8;
      const below = bottom - t.bottom - gap, above = t.top - top - gap;
      menu.style.removeProperty("max-height");
      const natural = menu.getBoundingClientRect().height;
      const up = natural > below && above > below;
      if (up) wrap.setAttribute("data-side", "top");
      else wrap.removeAttribute("data-side");
      const room = Math.max(96, up ? above : below);
      if (natural > room) menu.style.maxHeight = `${Math.floor(room)}px`;
    }
    function outside(e) { if (!menu.contains(e.target) && !trigger.contains(e.target)) close(false); }
    function onKey(e) {
      const list = opts();
      const i = list.indexOf(current());
      switch (e.key) {
        case "ArrowDown": e.preventDefault(); if (!isOpen()) open(); else highlight(list[Math.min(i + 1, list.length - 1)]); break;
        case "ArrowUp": e.preventDefault(); if (!isOpen()) open(true); else highlight(list[Math.max(i - 1, 0)]); break;
        case "Home": if (isOpen()) { e.preventDefault(); highlight(list[0]); } break;
        case "End": if (isOpen()) { e.preventDefault(); highlight(list[list.length - 1]); } break;
        case "Enter": case " ":
          if (e.key === " " && trigger.tagName === "INPUT") return;
          e.preventDefault(); if (!isOpen()) open(); else pick(current()); break;
        case "Escape": if (isOpen()) { e.preventDefault(); e.stopPropagation(); close(); } break;
        case "Tab": close(false); break;
        default:
          if (e.key.length === 1 && !e.metaKey && !e.ctrlKey && trigger.tagName !== "INPUT") {
            const now = Date.now();
            typed = now - typedAt > 600 ? e.key.toLowerCase() : typed + e.key.toLowerCase();
            typedAt = now;
            if (!isOpen()) open();
            const hit = opts().find((o) => o.textContent.trim().toLowerCase().startsWith(typed));
            if (hit) highlight(hit);
          }
      }
    }
    function onInputKey(e) {
      if (!trigger.isConnected || !isOpen()) return;
      if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); close(false); }
      else if (e.key === "Tab") close(false);
      else if (["ArrowDown", "ArrowUp", "Enter"].includes(e.key)) onKey(e);
    }
    const onTriggerClick = () => (isOpen() ? close() : open());
    function onHover(e) { const o = e.target.closest('[role="option"]'); if (o && o.getAttribute("aria-disabled") !== "true" && o !== current()) highlight(o, false); }
    const onMenuClick = (e) => pick(e.target.closest('[role="option"]'));
    // A re-render of the options (a filter typed) must not leave the highlight on a removed node.
    const observer = typeof MutationObserver === "undefined" ? null : new MutationObserver(() => {
      if (!isOpen()) return;
      flip();
      const list = opts(), c = current();
      if (c && list.includes(c)) { if (owner().getAttribute("aria-activedescendant") !== c.id) highlight(c); }
      else highlight(list.find((o) => o.getAttribute("aria-selected") === "true") || list[0]);
    });
    observer?.observe(menu, { childList: true, subtree: true });
    if (input) {
      input.setAttribute("aria-controls", menu.id);
      input.setAttribute("aria-expanded", String(isOpen()));
      input.addEventListener("keydown", onInputKey);
    }
    trigger.addEventListener("click", onTriggerClick);
    trigger.addEventListener("keydown", onKey);
    menu.addEventListener("keydown", onKey);
    menu.addEventListener("pointermove", onHover);
    menu.addEventListener("click", onMenuClick);
    function dispose() {
      observer?.disconnect();
      input?.removeEventListener("keydown", onInputKey);
      trigger.removeEventListener("click", onTriggerClick);
      trigger.removeEventListener("keydown", onKey);
      menu.removeEventListener("keydown", onKey);
      menu.removeEventListener("pointermove", onHover);
      menu.removeEventListener("click", onMenuClick);
      document.removeEventListener("pointerdown", outside, true);
      window.removeEventListener("resize", flip);
      trigger.removeAttribute("aria-activedescendant");
      for (const name of ["aria-controls", "aria-expanded", "aria-activedescendant"]) input?.removeAttribute(name);
    }
    return { open, close, highlight, isOpen, dispose };
  }

  /* ── Tabs and segmented ── */

  /** Roving tabindex with automatic activation. Works for role="tablist" (tabs, aria-selected)
   *  and role="radiogroup" (segmented, aria-checked). ←→ (and ↑↓ for radiogroups), Home, End;
   *  disabled items are skipped by arrows. onChange(item, index) fires on every activation.
   *  A .mcp-tabs__indicator in the list glides under the open tab (pointer) or jumps (keyboard). */
  function rovingTabs(list, { onChange } = {}) {
    const radio = list.getAttribute("role") === "radiogroup";
    const sel = radio ? "aria-checked" : "aria-selected";
    const items = () => Array.from(list.querySelectorAll(radio ? '[role="radio"]' : '[role="tab"]'));
    const enabled = () => items().filter((t) => t.getAttribute("aria-disabled") !== "true");
    const indicator = list.querySelector(".mcp-tabs__indicator");
    function place(instant) {
      if (!indicator) return;
      const t = items().find((n) => n.getAttribute(sel) === "true");
      if (!t) return;
      indicator.toggleAttribute("data-instant", !!instant);
      indicator.style.setProperty("--x", `${t.offsetLeft}px`);
      indicator.style.setProperty("--w", `${t.offsetWidth}`);
    }
    function activate(t, viaKey) {
      if (!t || t.getAttribute("aria-disabled") === "true") return;
      for (const n of items()) { const on = n === t; n.setAttribute(sel, String(on)); n.tabIndex = on ? 0 : -1; }
      if (!radio) for (const n of items()) { const p = n.getAttribute("aria-controls"); if (p) { const panel = document.getElementById(p); if (panel) panel.hidden = n !== t; } }
      place(viaKey);
      if (viaKey) t.focus();
      if (onChange) onChange(t, items().indexOf(t));
    }
    for (const n of items()) n.tabIndex = n.getAttribute(sel) === "true" ? 0 : -1;
    list.addEventListener("click", (e) => { const t = e.target.closest(radio ? '[role="radio"]' : '[role="tab"]'); if (t && list.contains(t)) activate(t, false); });
    list.addEventListener("keydown", (e) => {
      const keys = radio ? ["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End"] : ["ArrowLeft", "ArrowRight", "Home", "End"];
      if (radio && e.key === " ") { e.preventDefault(); activate(document.activeElement, true); return; }
      if (!keys.includes(e.key)) return;
      e.preventDefault();
      const list2 = enabled();
      const i = list2.indexOf(document.activeElement);
      const next = e.key === "Home" ? 0 : e.key === "End" ? list2.length - 1
        : (i + (e.key === "ArrowLeft" || e.key === "ArrowUp" ? -1 : 1) + list2.length) % list2.length;
      activate(list2[next], true);
    });
    requestAnimationFrame(() => place(true));
    return { activate, place };
  }

  /* ── Disclosure ── */

  /** Toggle `aria-expanded` on `button`; CSS reveals the target. Rows (.mcp-table-row) and panel
   *  sections (.mcp-panel-section__head) are handled by delegation: see bindDisclosure. */
  function toggle(button, force) {
    const open = force ?? button.getAttribute("aria-expanded") !== "true";
    button.setAttribute("aria-expanded", String(open));
    const row = button.closest(".mcp-table-row");
    if (row && row.contains(button) && button.classList.contains("mcp-table-row__chevron")) {
      row.setAttribute("aria-expanded", String(open));
      button.setAttribute("aria-label", button.getAttribute(open ? "data-label-open" : "data-label-closed") || button.getAttribute("aria-label") || "");
    }
    return open;
  }
  /** One listener for every disclosure under `scope`: row chevrons (the row's only tab stop; a
   *  pointer click anywhere on the row toggles it), panel section heads, and footer expand links.
   *  Clicks inside a section head's meta slot (e.g. a segmented control) never toggle the fold. */
  function bindDisclosure(scope, onToggle) {
    scope.addEventListener("click", (e) => {
      if (e.target.closest(".mcp-panel-section__meta, .mcp-table-row__detail, a, input")) return;
      const head = e.target.closest("button.mcp-panel-section__head, .mcp-panel-section__toggle, .mcp-table-row__chevron");
      let button = head;
      if (!button) {
        const row = e.target.closest(".mcp-table-row");
        if (!row || e.target.closest("button:not(.mcp-table-row__chevron)")) return;
        button = row.querySelector(":scope > .mcp-table-row__lane .mcp-table-row__chevron");
        if (!button) return;
      }
      const open = toggle(button);
      if (onToggle) onToggle(button, open);
    });
  }

  /* ── Copy ── */

  const copyTimers = new WeakMap();
  /** Copy `text`; when it worked, `button` shows the check (icon buttons) or "✓ Copied" for 1.5s and
   *  "Copied" is announced. The feedback lives on the node, so it survives a morph re-render, and a
   *  second click while it shows keeps the original label. Resolves to whether the copy worked. */
  async function copyText(text, button, { announceText = "Copied", hold = 1500 } = {}) {
    let ok = false;
    try { await navigator.clipboard.writeText(String(text)); ok = true; } catch {}
    if (!ok) {
      try {
        const area = document.createElement("textarea");
        area.value = String(text);
        area.setAttribute("readonly", "");
        area.style.position = "fixed"; area.style.opacity = "0";
        document.body.appendChild(area);
        area.select();
        ok = document.execCommand("copy");
        area.remove();
      } catch {}
    }
    if (!button || !ok) return ok;
    button.dataset.origHtml ??= button.innerHTML;
    button.dataset.copied = "";
    const iconOnly = button.classList.contains("mcp-icon-button");
    const size = !iconOnly || button.dataset.size === "xs" ? 12 : 14;
    button.innerHTML = iconOnly ? icon("check", size) : `${icon("check", size)}Copied`;
    announce(announceText);
    clearTimeout(copyTimers.get(button));
    copyTimers.set(button, setTimeout(() => {
      delete button.dataset.copied;
      button.innerHTML = button.dataset.origHtml;
      delete button.dataset.origHtml;
    }, hold));
    return ok;
  }
  /** McpCopyButton: wire one button to copy getText() (a string or a function). */
  function copyButton(button, getText, options) {
    button.addEventListener("click", () => copyText(typeof getText === "function" ? getText() : getText, button, options));
  }

  /* ── Flavor logos ── */

  // Flavor marks, 24px grid. A flavor with no mark gets Lucide `box`.
  const FLAVOR_MARKS = {
    "kubernetes": "<g transform=\"translate(0 0.3) scale(1)\"><path d=\"M20.3 6.3C20.1 5.9 19.9 5.6 19.5 5.5L12.6 2.1C12.4 2 12.2 2 12 2C11.8 2 11.6 2 11.4 2L4.4 5.4C4.1 5.6 3.8 5.9 3.8 6.3L2 13.8C2 14.2 2 14.6 2.3 14.9L7.1 20.9C7.4 21.1 7.8 21.3 8.1 21.3H15.8C16.3 21.4 16.6 21.2 16.9 20.9L21.7 14.9C21.9 14.6 22 14.2 22 13.8L20.3 6.3Z\" fill=\"#326DE6\"/><path d=\"M19.2 13.5C19.1 13.5 19.1 13.5 19.2 13.5C19.1 13.4 19.1 13.4 19 13.4C19 13.4 18.9 13.4 18.8 13.4C18.7 13.4 18.7 13.4 18.6 13.4H18.6C18.4 13.4 18.1 13.3 17.8 13.3C17.8 13.2 17.7 13.2 17.7 13.1C17.7 13.1 17.6 13.1 17.6 13.1L17.5 13C17.6 12.4 17.5 11.7 17.4 11C17.2 10.4 16.9 9.7 16.6 9.1L16.7 9V9C16.7 8.9 16.7 8.8 16.8 8.8C17 8.6 17.2 8.5 17.4 8.3C17.5 8.3 17.5 8.3 17.6 8.3C17.6 8.2 17.7 8.2 17.8 8.1C17.8 8.1 17.9 8.1 17.9 8.1C17.9 8.1 17.9 8.1 17.9 8.1C18.1 7.9 18.2 7.6 18 7.4C17.9 7.3 17.8 7.3 17.7 7.3C17.6 7.3 17.4 7.3 17.4 7.4L17.3 7.4C17.3 7.4 17.3 7.4 17.3 7.4C17.2 7.5 17.1 7.6 17.1 7.7C17.1 7.7 17 7.7 17 7.7C16.8 7.9 16.6 8.1 16.4 8.2C16.4 8.3 16.3 8.3 16.3 8.3C16.3 8.3 16.2 8.3 16.2 8.3L16 8.4C15.8 8.2 15.6 8 15.4 7.9C14.6 7.2 13.5 6.8 12.5 6.7L12.4 6.5L12.4 6.5C12.3 6.4 12.3 6.3 12.3 6.3C12.3 6 12.3 5.8 12.3 5.5V5.5C12.3 5.4 12.4 5.4 12.4 5.3C12.4 5.3 12.4 5.2 12.4 5.1V4.9C12.4 4.7 12.3 4.5 12 4.5C11.9 4.5 11.8 4.5 11.7 4.6C11.6 4.7 11.5 4.8 11.5 4.9V5C11.5 5.1 11.5 5.2 11.6 5.3C11.6 5.4 11.6 5.4 11.6 5.5V5.5C11.6 5.7 11.6 6 11.6 6.3C11.6 6.3 11.6 6.4 11.5 6.4L11.5 6.5L11.5 6.6C11.2 6.7 11 6.7 10.7 6.8C9.6 7 8.6 7.6 7.9 8.4L7.8 8.3H7.7C7.7 8.3 7.7 8.3 7.6 8.3C7.6 8.3 7.5 8.3 7.5 8.2C7.3 8.1 7.1 7.9 6.9 7.7C6.9 7.7 6.9 7.7 6.8 7.6C6.8 7.6 6.7 7.5 6.7 7.4C6.6 7.4 6.6 7.4 6.6 7.4C6.6 7.4 6.6 7.4 6.6 7.4C6.5 7.3 6.4 7.2 6.2 7.2C6.1 7.2 6 7.3 5.9 7.4C5.8 7.6 5.8 7.9 6 8C6 8 6 8.1 6 8.1C6 8.1 6.1 8.1 6.1 8.1C6.2 8.2 6.2 8.2 6.3 8.2C6.4 8.3 6.4 8.3 6.5 8.3C6.7 8.5 6.9 8.6 7.1 8.8C7.2 8.8 7.2 8.9 7.2 9V9L7.3 9.1C7.3 9.2 7.3 9.2 7.3 9.2C6.5 10.4 6.3 11.7 6.5 13L6.3 13C6.3 13.1 6.3 13.1 6.3 13.1C6.2 13.1 6.2 13.2 6.1 13.2C5.9 13.3 5.6 13.3 5.3 13.4H5.3C5.3 13.4 5.2 13.4 5.2 13.4C5.1 13.4 5 13.4 4.9 13.4C4.9 13.4 4.9 13.4 4.8 13.4C4.8 13.4 4.8 13.4 4.8 13.4C4.5 13.5 4.4 13.7 4.4 14C4.4 14.2 4.6 14.3 4.9 14.3C4.9 14.3 4.9 14.3 5 14.3C5 14.3 5 14.3 5 14.2C5 14.2 5 14.2 5.1 14.2C5.2 14.2 5.3 14.2 5.3 14.1C5.4 14.1 5.4 14.1 5.5 14.1H5.5C5.7 14 6 13.9 6.2 13.9H6.2C6.3 13.9 6.4 13.9 6.4 13.9C6.5 13.9 6.5 14 6.5 14L6.7 13.9C7 15 7.6 15.9 8.5 16.6C8.7 16.8 8.9 16.9 9.1 17L9.1 17.2C9.1 17.2 9.1 17.2 9.1 17.2C9.1 17.3 9.1 17.4 9.1 17.5C9 17.7 8.9 17.9 8.7 18.1V18.2C8.7 18.2 8.7 18.2 8.6 18.3C8.6 18.3 8.6 18.4 8.5 18.5C8.5 18.5 8.5 18.6 8.4 18.6C8.4 18.6 8.4 18.6 8.4 18.6C8.3 18.8 8.4 19.1 8.6 19.2C8.6 19.2 8.7 19.3 8.8 19.3C9 19.3 9.1 19.1 9.2 19C9.2 19 9.2 19 9.2 19C9.2 18.9 9.3 18.9 9.3 18.9C9.3 18.8 9.4 18.7 9.4 18.6L9.4 18.5C9.5 18.3 9.6 18 9.7 17.8C9.8 17.7 9.8 17.7 9.9 17.7C9.9 17.7 9.9 17.7 9.9 17.6L10 17.5C10.7 17.7 11.3 17.8 12 17.8C12.4 17.8 12.8 17.8 13.2 17.7C13.5 17.6 13.7 17.5 14 17.5L14.1 17.6C14.1 17.6 14.1 17.6 14.1 17.7C14.2 17.7 14.2 17.7 14.3 17.8C14.4 18 14.5 18.3 14.6 18.5V18.5L14.6 18.6C14.6 18.7 14.7 18.8 14.7 18.9C14.7 18.9 14.7 18.9 14.7 19C14.7 19 14.7 19 14.8 19C14.9 19.1 15 19.3 15.2 19.3C15.3 19.3 15.3 19.2 15.4 19.2C15.5 19.2 15.6 19.1 15.6 19C15.6 18.8 15.6 18.7 15.6 18.6C15.6 18.6 15.5 18.6 15.5 18.6C15.5 18.6 15.5 18.5 15.5 18.5C15.5 18.4 15.4 18.3 15.3 18.3C15.3 18.2 15.3 18.2 15.2 18.2V18.1C15.1 17.9 15 17.7 14.9 17.5C14.9 17.4 14.9 17.3 14.9 17.2C14.9 17.2 14.9 17.2 14.9 17.2L14.9 17C16 16.3 16.9 15.2 17.4 13.9L17.5 13.9C17.6 13.9 17.6 13.9 17.6 13.9C17.6 13.9 17.7 13.9 17.7 13.9H17.8C18 13.9 18.3 14 18.5 14.1H18.5C18.6 14.1 18.6 14.1 18.7 14.1C18.7 14.2 18.8 14.2 18.9 14.2C18.9 14.2 19 14.2 19 14.2C19 14.2 19 14.2 19 14.2C19.1 14.3 19.1 14.3 19.2 14.3C19.4 14.3 19.5 14.1 19.6 13.9C19.5 13.7 19.4 13.5 19.2 13.5ZM12.6 12.8L12 13.1L11.3 12.8L11.2 12.1L11.6 11.6H12.3L12.7 12.1L12.6 12.8ZM16.3 11.3C16.4 11.8 16.4 12.3 16.4 12.7L14.2 12.1C14 12.1 13.9 11.9 13.9 11.7C14 11.6 14 11.5 14 11.5L15.8 9.9C16 10.4 16.2 10.8 16.3 11.3ZM15.1 9.1L13.2 10.4C13.1 10.5 12.8 10.5 12.7 10.3C12.7 10.3 12.6 10.2 12.6 10.2L12.5 7.9C13.5 8 14.4 8.4 15.1 9.1ZM10.9 7.9L11.4 7.8L11.3 10.1C11.3 10.3 11.1 10.5 10.9 10.5C10.8 10.5 10.7 10.5 10.7 10.4L8.8 9.1C9.4 8.5 10.1 8.1 10.9 7.9ZM8.1 9.9L9.8 11.5C10 11.6 10 11.8 9.9 12C9.8 12 9.8 12.1 9.7 12.1L7.5 12.7C7.4 11.8 7.6 10.8 8.1 9.9ZM7.8 13.8L10 13.4C10.2 13.4 10.4 13.5 10.4 13.7C10.4 13.8 10.4 13.9 10.4 13.9L9.5 16.1C8.7 15.5 8.1 14.7 7.8 13.8ZM12.9 16.7C12.6 16.7 12.3 16.8 11.9 16.8C11.5 16.8 11 16.7 10.5 16.5L11.6 14.5C11.7 14.4 11.9 14.3 12.1 14.4C12.1 14.5 12.2 14.5 12.3 14.6L13.4 16.6C13.2 16.6 13.1 16.6 12.9 16.7ZM15.7 14.7C15.4 15.2 14.9 15.7 14.4 16L13.5 13.9C13.4 13.7 13.5 13.5 13.7 13.4C13.7 13.4 13.8 13.4 13.9 13.4L16.2 13.8C16 14.1 15.9 14.4 15.7 14.7Z\" fill=\"white\"/></g>",
    "s3": "<g transform=\"translate(-0.3 0) scale(1)\"><path fill-rule=\"evenodd\" clip-rule=\"evenodd\" d=\"M19.1 5.5L15.6 12L19.1 18.6L20.5 17.8V6.3L19.1 5.5Z\" fill=\"#E25444\"/><path fill-rule=\"evenodd\" clip-rule=\"evenodd\" d=\"M19.1 5.5L12.2 6.3L8.6 12L12.2 17.8L19.1 18.6V5.5Z\" fill=\"#7B1D13\"/><path fill-rule=\"evenodd\" clip-rule=\"evenodd\" d=\"M5.1 5.5L4 6V18.1L5.1 18.6L12.2 12L5.1 5.5Z\" fill=\"#58150D\"/><path fill-rule=\"evenodd\" clip-rule=\"evenodd\" d=\"M5.1 5.4L12.2 7.4V16.9L5.1 18.6V5.4Z\" fill=\"#E25444\"/><path fill-rule=\"evenodd\" clip-rule=\"evenodd\" d=\"M12.2 8.4L9.2 8L12.2 4.6L15.2 8L12.2 8.4Z\" fill=\"#58150D\"/><path fill-rule=\"evenodd\" clip-rule=\"evenodd\" d=\"M15.2 8L12.2 8.5L9.2 8V4.6\" fill=\"#58150D\"/><path fill-rule=\"evenodd\" clip-rule=\"evenodd\" d=\"M12.2 15.6L9.2 16.1L12.2 19.1L15.2 16.1L12.2 15.6Z\" fill=\"#58150D\"/><path fill-rule=\"evenodd\" clip-rule=\"evenodd\" d=\"M12.2 2L9.2 3.6V8L12.2 7.1L12.2 2Z\" fill=\"#7B1D13\"/><path fill-rule=\"evenodd\" clip-rule=\"evenodd\" d=\"M12.2 9.5L9.2 9.8V14.2L12.2 14.6V9.5Z\" fill=\"#7B1D13\"/><path fill-rule=\"evenodd\" clip-rule=\"evenodd\" d=\"M12.2 16.9L9.2 16.1V20.4L12.2 22V16.9Z\" fill=\"#7B1D13\"/><path fill-rule=\"evenodd\" clip-rule=\"evenodd\" d=\"M15.2 16.1L12.2 16.9V22L15.2 20.4V16.1Z\" fill=\"#E25444\"/><path fill-rule=\"evenodd\" clip-rule=\"evenodd\" d=\"M12.2 9.5L15.2 9.8V14.2L12.2 14.6V9.5Z\" fill=\"#E25444\"/><path fill-rule=\"evenodd\" clip-rule=\"evenodd\" d=\"M12.2 2L15.2 3.6V8L12.2 7.1V2Z\" fill=\"#E25444\"/></g>",
    "aws": "<g transform=\"translate(1 0.5) scale(0.9)\"><path d=\"M7.3 10.7C7.3 11 7.3 11.2 7.3 11.4C7.4 11.5 7.5 11.7 7.6 11.9C7.6 11.9 7.6 12 7.6 12.1C7.6 12.1 7.6 12.2 7.5 12.3L7 12.6C7 12.6 6.9 12.6 6.8 12.6C6.8 12.6 6.7 12.6 6.6 12.5C6.5 12.4 6.4 12.3 6.4 12.2C6.3 12.1 6.2 11.9 6.1 11.8C5.6 12.4 4.9 12.8 4 12.8C3.4 12.8 2.9 12.6 2.6 12.3C2.2 11.9 2 11.4 2 10.9C2 10.2 2.2 9.7 2.7 9.4C3.1 9 3.7 8.8 4.5 8.8C4.7 8.8 5 8.8 5.2 8.9C5.5 8.9 5.8 9 6.1 9V8.5C6.1 7.9 5.9 7.6 5.7 7.3C5.5 7.1 5.1 7 4.5 7C4.3 7 4 7 3.8 7.1C3.5 7.2 3.2 7.2 3 7.3C2.9 7.4 2.8 7.4 2.7 7.4C2.7 7.5 2.6 7.5 2.6 7.5C2.5 7.5 2.4 7.4 2.4 7.2V6.9C2.4 6.8 2.5 6.7 2.5 6.6C2.5 6.6 2.6 6.5 2.7 6.5C3 6.3 3.3 6.2 3.6 6.2C4 6.1 4.3 6 4.7 6C5.6 6 6.2 6.2 6.6 6.6C7 7 7.2 7.6 7.2 8.4V10.7H7.3ZM4.3 11.8C4.6 11.8 4.8 11.8 5.1 11.7C5.3 11.6 5.6 11.4 5.7 11.2C5.9 11.1 6 10.9 6 10.8C6 10.6 6.1 10.4 6.1 10.1V9.8C5.9 9.8 5.6 9.7 5.4 9.7C5.2 9.7 4.9 9.7 4.7 9.7C4.2 9.7 3.9 9.8 3.6 10C3.4 10.2 3.3 10.4 3.3 10.8C3.3 11.1 3.4 11.4 3.6 11.6C3.7 11.7 4 11.8 4.3 11.8ZM10.1 12.6C10 12.6 9.9 12.6 9.9 12.5C9.8 12.5 9.7 12.4 9.7 12.3L8 6.7C8 6.5 7.9 6.4 7.9 6.4C7.9 6.3 8 6.2 8.1 6.2H8.8C9 6.2 9 6.2 9.1 6.3C9.2 6.3 9.2 6.4 9.2 6.5L10.5 11.3L11.6 6.5C11.6 6.4 11.7 6.3 11.7 6.3C11.8 6.2 11.9 6.2 12 6.2H12.6C12.7 6.2 12.8 6.2 12.9 6.3C12.9 6.3 13 6.4 13 6.5L14.2 11.4L15.4 6.5C15.5 6.4 15.5 6.3 15.6 6.3C15.6 6.2 15.7 6.2 15.8 6.2H16.5C16.6 6.2 16.7 6.2 16.7 6.4C16.7 6.4 16.7 6.4 16.7 6.5C16.7 6.5 16.7 6.6 16.6 6.7L14.9 12.3C14.8 12.4 14.8 12.5 14.7 12.5C14.7 12.6 14.6 12.6 14.5 12.6H13.8C13.7 12.6 13.6 12.6 13.5 12.5C13.5 12.5 13.4 12.4 13.4 12.3L12.3 7.6L11.2 12.2C11.1 12.4 11.1 12.5 11 12.5C11 12.6 10.9 12.6 10.7 12.6H10.1ZM19.4 12.8C19 12.8 18.7 12.8 18.3 12.7C17.9 12.6 17.7 12.5 17.5 12.4C17.4 12.3 17.3 12.2 17.3 12.2C17.2 12.1 17.2 12 17.2 12V11.6C17.2 11.5 17.3 11.4 17.4 11.4C17.4 11.4 17.5 11.4 17.5 11.4C17.6 11.4 17.6 11.4 17.7 11.5C17.9 11.6 18.2 11.7 18.5 11.7C18.8 11.8 19.1 11.8 19.3 11.8C19.8 11.8 20.2 11.7 20.4 11.6C20.6 11.4 20.8 11.2 20.8 10.9C20.8 10.7 20.7 10.5 20.6 10.4C20.5 10.2 20.2 10.1 19.9 10L18.8 9.7C18.3 9.5 17.9 9.3 17.6 8.9C17.4 8.6 17.3 8.3 17.3 7.9C17.3 7.6 17.3 7.3 17.5 7.1C17.6 6.9 17.8 6.7 18 6.5C18.2 6.3 18.5 6.2 18.8 6.1C19 6 19.3 6 19.7 6C19.8 6 20 6 20.1 6C20.3 6.1 20.5 6.1 20.6 6.1C20.8 6.1 20.9 6.2 21 6.2C21.2 6.3 21.3 6.3 21.3 6.4C21.4 6.4 21.5 6.5 21.6 6.5C21.6 6.6 21.6 6.7 21.6 6.8V7.1C21.6 7.3 21.6 7.3 21.5 7.3C21.4 7.3 21.3 7.3 21.2 7.3C20.8 7.1 20.3 7 19.8 7C19.4 7 19 7 18.8 7.2C18.6 7.3 18.5 7.5 18.5 7.8C18.5 8 18.6 8.2 18.7 8.3C18.8 8.5 19.1 8.6 19.5 8.7L20.5 9.1C21 9.2 21.4 9.5 21.6 9.8C21.9 10.1 22 10.4 22 10.8C22 11.1 21.9 11.4 21.8 11.6C21.7 11.9 21.5 12.1 21.3 12.2C21 12.4 20.8 12.6 20.5 12.7C20.1 12.8 19.8 12.8 19.4 12.8Z\" fill=\"currentColor\"/><path fill-rule=\"evenodd\" clip-rule=\"evenodd\" d=\"M20.8 16.3C18.4 18.1 15 19 12 19C7.8 19 4.1 17.5 1.2 14.9C1 14.7 1.2 14.4 1.5 14.6C4.5 16.4 8.3 17.4 12.2 17.4C14.9 17.4 17.8 16.9 20.4 15.8C20.8 15.6 21.2 16 20.8 16.3Z\" fill=\"#FF6200\"/><path fill-rule=\"evenodd\" clip-rule=\"evenodd\" d=\"M21.8 15.2C21.5 14.8 19.8 15 19 15.1C18.8 15.1 18.7 14.9 18.9 14.8C20.3 13.8 22.5 14.1 22.8 14.4C23.1 14.7 22.7 17 21.5 18C21.3 18.2 21.1 18.1 21.2 17.9C21.4 17.2 22.1 15.6 21.8 15.2Z\" fill=\"#FF6200\"/></g>",
    "google": "<g transform=\"translate(0.2 0) scale(1)\"><path d=\"M21.6 12.2C21.6 11.5 21.5 10.8 21.4 10.2H12V14.1H17.4C17.1 15.3 16.4 16.4 15.4 17.1V19.6H18.6C20.5 17.8 21.6 15.3 21.6 12.2Z\" fill=\"#4285F4\"/><path d=\"M12 22C14.7 22 17 21.1 18.6 19.6L15.4 17.1C14.5 17.7 13.3 18 12 18C9.4 18 7.2 16.3 6.4 13.9H3.1V16.5C4.7 19.8 8.1 22 12 22Z\" fill=\"#34A853\"/><path d=\"M6.4 13.9C6.2 13.3 6.1 12.7 6.1 12C6.1 11.3 6.2 10.7 6.4 10.1V7.5H3.1C2.4 8.9 2 10.4 2 12C2 13.6 2.4 15.1 3.1 16.5L5.7 14.5L6.4 13.9Z\" fill=\"#FBBC05\"/><path d=\"M12 6C13.5 6 14.8 6.5 15.8 7.5L18.7 4.6C17 3 14.7 2 12 2C8.1 2 4.7 4.2 3.1 7.5L6.4 10.1C7.2 7.7 9.4 6 12 6Z\" fill=\"#EA4335\"/></g>",
    "vertex": "<g transform=\"translate(0.3 0)\"><path d=\"M3.7 14.6L11.7 20.4\" stroke=\"#AECBFA\" stroke-width=\"1.6\" stroke-linecap=\"round\" fill=\"none\"/><path d=\"M11.7 20.4L19.8 14.6\" stroke=\"#669DF6\" stroke-width=\"1.6\" stroke-linecap=\"round\" fill=\"none\"/><circle cx=\"11.7\" cy=\"20.4\" r=\"1.2\" stroke=\"#4285F4\" stroke-width=\"0.8\" fill=\"none\"/><rect x=\"4.47\" y=\"2.1\" width=\"1.62\" height=\"3.63\" rx=\"0.81\" fill=\"#AECBFA\"/><circle cx=\"5.26\" cy=\"7.3\" r=\"0.82\" fill=\"#AECBFA\"/><circle cx=\"5.26\" cy=\"9.68\" r=\"0.82\" fill=\"#AECBFA\"/><circle cx=\"5.26\" cy=\"12.05\" r=\"0.82\" fill=\"#AECBFA\"/><circle cx=\"8.49\" cy=\"5.28\" r=\"0.82\" fill=\"#AECBFA\"/><circle cx=\"8.49\" cy=\"7.67\" r=\"0.82\" fill=\"#AECBFA\"/><rect x=\"7.68\" y=\"9.2\" width=\"1.61\" height=\"3.63\" rx=\"0.8\" fill=\"#AECBFA\"/><circle cx=\"8.49\" cy=\"14.4\" r=\"0.82\" fill=\"#AECBFA\"/><circle cx=\"11.72\" cy=\"7.67\" r=\"0.82\" fill=\"#669DF6\"/><circle cx=\"11.72\" cy=\"10.05\" r=\"0.82\" fill=\"#669DF6\"/><rect x=\"10.91\" y=\"11.69\" width=\"1.62\" height=\"3.57\" rx=\"0.81\" fill=\"#669DF6\"/><circle cx=\"11.72\" cy=\"16.82\" r=\"0.82\" fill=\"#669DF6\"/><circle cx=\"14.95\" cy=\"5.28\" r=\"0.82\" fill=\"#4285F4\"/><rect x=\"14.13\" y=\"6.75\" width=\"1.62\" height=\"3.73\" rx=\"0.81\" fill=\"#4285F4\"/><circle cx=\"14.95\" cy=\"12.01\" r=\"0.82\" fill=\"#4285F4\"/><circle cx=\"14.95\" cy=\"14.4\" r=\"0.82\" fill=\"#4285F4\"/><circle cx=\"18.17\" cy=\"2.91\" r=\"0.82\" fill=\"#4285F4\"/><rect x=\"17.35\" y=\"4.45\" width=\"1.61\" height=\"3.64\" rx=\"0.8\" fill=\"#4285F4\"/><circle cx=\"18.17\" cy=\"9.64\" r=\"0.82\" fill=\"#4285F4\"/><circle cx=\"18.17\" cy=\"12.06\" r=\"0.82\" fill=\"#4285F4\"/></g>",
    "mlflow": "<path d=\"M17.8 3.8C13.7 1 8.2 1.5 4.8 5.1C1.3 8.7 1.1 14.3 4.1 18.2L7.2 16C5.7 14.1 5.4 11.5 6.4 9.3C7.4 7.1 9.6 5.7 12 5.7V8.1L17.8 3.8Z\" fill=\"#43C9ED\"/><path d=\"M6.2 20.2C10.3 23 15.8 22.5 19.2 18.9C22.7 15.3 22.9 9.7 19.9 5.8L16.8 8C18.3 9.9 18.6 12.5 17.6 14.7C16.6 16.9 14.4 18.3 12 18.3V15.9L6.2 20.2Z\" fill=\"#0194E2\"/>",
    "slack": "<path d=\"M6.2 14.6C6.2 15.8 5.3 16.7 4.1 16.7C2.9 16.7 2 15.8 2 14.6C2 13.5 2.9 12.5 4.1 12.5H6.2V14.6Z\" fill=\"#E01E5A\"/><path d=\"M7.3 14.6C7.3 13.5 8.2 12.5 9.4 12.5C10.5 12.5 11.5 13.5 11.5 14.6V19.9C11.5 21.1 10.5 22 9.4 22C8.2 22 7.3 21.1 7.3 19.9V14.6Z\" fill=\"#E01E5A\"/><path d=\"M9.4 6.2C8.2 6.2 7.3 5.3 7.3 4.1C7.3 2.9 8.2 2 9.4 2C10.5 2 11.5 2.9 11.5 4.1V6.2H9.4Z\" fill=\"#36C5F0\"/><path d=\"M9.4 7.3C10.5 7.3 11.5 8.2 11.5 9.4C11.5 10.5 10.5 11.5 9.4 11.5H4.1C2.9 11.5 2 10.5 2 9.4C2 8.2 2.9 7.3 4.1 7.3H9.4Z\" fill=\"#36C5F0\"/><path d=\"M17.8 9.4C17.8 8.2 18.7 7.3 19.9 7.3C21.1 7.3 22 8.2 22 9.4C22 10.5 21.1 11.5 19.9 11.5H17.8V9.4Z\" fill=\"#2EB67D\"/><path d=\"M16.7 9.4C16.7 10.5 15.8 11.5 14.6 11.5C13.5 11.5 12.5 10.5 12.5 9.4V4.1C12.5 2.9 13.5 2 14.6 2C15.8 2 16.7 2.9 16.7 4.1V9.4Z\" fill=\"#2EB67D\"/><path d=\"M14.6 17.8C15.8 17.8 16.7 18.7 16.7 19.9C16.7 21.1 15.8 22 14.6 22C13.5 22 12.5 21.1 12.5 19.9V17.8H14.6Z\" fill=\"#ECB22E\"/><path d=\"M14.6 16.7C13.5 16.7 12.5 15.8 12.5 14.6C12.5 13.5 13.5 12.5 14.6 12.5H19.9C21.1 12.5 22 13.5 22 14.6C22 15.8 21.1 16.7 19.9 16.7H14.6Z\" fill=\"#ECB22E\"/>",
    "local": "<g transform=\"translate(0.7 0.8) scale(0.9)\"><path d=\"M21.3 19.1H14.6C14.3 18.1 13.6 17.4 12.7 17.2V15.7C12.7 15.4 12.4 15.1 12 15.1C11.6 15.1 11.3 15.4 11.3 15.7V17.2C10.4 17.4 9.7 18.1 9.4 19.1H2.7C2.3 19.1 2 19.4 2 19.7C2 20.1 2.3 20.4 2.7 20.4H9.4C9.7 21.6 10.8 22.4 12 22.4C13.2 22.4 14.3 21.6 14.6 20.4H21.3C21.7 20.4 22 20.1 22 19.7C22 19.4 21.7 19.1 21.3 19.1H21.3ZM12 21.1C11.3 21.1 10.7 20.5 10.7 19.7C10.7 19 11.3 18.4 12 18.4C12.7 18.4 13.3 19 13.3 19.7C13.3 20.5 12.7 21.1 12 21.1Z\" fill=\"#9CA3AF\"/><path fill-rule=\"evenodd\" clip-rule=\"evenodd\" d=\"M13.6 12.7C13.6 12.3 13.9 11.9 14.4 11.9H18C18.4 11.9 18.7 12.3 18.7 12.7C18.7 13.1 18.4 13.4 18 13.4H14.4C13.9 13.4 13.6 13.1 13.6 12.7Z\" fill=\"#7A3EF4\"/><path fill-rule=\"evenodd\" clip-rule=\"evenodd\" d=\"M2.8 3C2.8 2 3.6 1.2 4.5 1.2H8.5C9 1.2 9.4 1.4 9.8 1.8L10.4 2.5C10.5 2.5 10.5 2.6 10.6 2.6H17.7C18.7 2.6 19.4 3.3 19.4 4.3V6.3H17.9V4.3C17.9 4.2 17.8 4.1 17.7 4.1H10.6C10.1 4.1 9.7 3.9 9.3 3.5L8.7 2.8C8.6 2.8 8.6 2.8 8.5 2.8H4.5C4.4 2.8 4.3 2.9 4.3 3V13.4H2.8V3Z\" fill=\"#9CA3AF\"/><path fill-rule=\"evenodd\" clip-rule=\"evenodd\" d=\"M6.1 7.3C6.1 6.4 6.9 5.6 7.9 5.6H19.2C20.2 5.6 21 6.4 21 7.3V13.8C21 15.3 19.8 16.4 18.3 16.4H5.2C3.9 16.4 2.8 15.4 2.8 14V10.8H4.3V14C4.3 14.5 4.7 14.9 5.2 14.9C5.7 14.9 6.1 14.5 6.1 14V7.3ZM7.5 14.9H18.3C19 14.9 19.5 14.4 19.5 13.8V7.3C19.5 7.2 19.4 7.1 19.2 7.1H7.9C7.8 7.1 7.6 7.2 7.6 7.3V14C7.6 14.4 7.6 14.7 7.5 14.9Z\" fill=\"#9CA3AF\"/></g>",
  };
  const FLAVOR_MARK = { kubernetes: "kubernetes", s3: "s3", aws: "aws", gcp: "google", vertex: "vertex", mlflow: "mlflow", slack: "slack", local: "local" };
  /** A stack-component flavor's mark at `size`, or Lucide `box` when the flavor has none. */
  function flavorLogo(flavor, size = 16) {
    const key = FLAVOR_MARK[String(flavor ?? "").toLowerCase()];
    if (!key) return icon("box", size, { class: "mcp-flavor-logo" });
    return `<svg class="mcp-flavor-logo" viewBox="0 0 24 24" width="${size}" height="${size}" aria-hidden="true">${FLAVOR_MARKS[key]}</svg>`;
  }

  /* ── Busy refresh, tooltip, drawer exit ── */

  /** Mark a refresh as running: the refresh glyph spins (static under reduced motion), content dims. */
  function setBusy(root, busy, text) {
    root.querySelectorAll('.mcp-icon-button[data-role="refresh"]').forEach((b) => b.setAttribute("aria-busy", String(busy)));
    root.querySelectorAll(".mcp-host-frame__content").forEach((c) => c.setAttribute("aria-busy", String(busy)));
    announce(busy ? text || "" : "", root);
  }

  /** Tooltips for [data-tooltip] (falls back to aria-label) on hover, keyboard focus and tap. 300ms
   *  first delay, none between neighbors. Mounts one .mcp-tooltip inside the app root so it inherits
   *  the theme tokens. The tip is visual only: text a screen reader needs goes in the control's own
   *  description (aria-describedby on a visually hidden node). */
  function tooltips(root) {
    // Hover and keyboard focus each own their tip: leaving with the pointer must not hide a tip
    // keyboard focus opened, and the other way around. The latest one to show wins.
    let tip = null, timer = 0, warm = false, coolTimer = 0, shownBy = null, target = null;
    const TARGET = "[data-tooltip], .mcp-icon-button[aria-label]";
    // A node removed, hidden or on its way out (a closed drawer's Close button) has no box to
    // point at; a hover timer that fires after that shows nothing.
    const gone = (node) => !node.isConnected || Boolean(node.closest('[hidden], [inert], [data-state="closing"]')) || node.checkVisibility?.() === false;
    function show(node, by) {
      if (gone(node)) return;
      const text = node.getAttribute("data-tooltip") || node.getAttribute("aria-label");
      if (!text) return;
      tip ??= el("div", { class: "mcp-tooltip", role: "tooltip", "aria-hidden": "true" });
      tip.textContent = text;
      root.append(tip);
      shownBy = by; target = node;
      const r = node.getBoundingClientRect(), t = tip.getBoundingClientRect();
      let left = Math.min(Math.max(8, r.left + r.width / 2 - t.width / 2), window.innerWidth - t.width - 8);
      let top = r.bottom + 6;
      if (top + t.height > window.innerHeight - 8) { top = r.top - t.height - 6; tip.style.setProperty("--origin", "bottom center"); }
      else tip.style.setProperty("--origin", "top center");
      tip.style.left = `${left}px`; tip.style.top = `${top}px`;
      warm = true;
    }
    function hide(by) {
      if (by && by !== shownBy) { if (by === "pointer") clearTimeout(timer); return; }
      clearTimeout(timer); tip?.remove();
      shownBy = target = null;
      clearTimeout(coolTimer); coolTimer = setTimeout(() => { warm = false; }, 300);
    }
    root.addEventListener("pointerover", (e) => {
      const node = e.target.closest(TARGET);
      if (!node || e.pointerType === "touch") return;
      clearTimeout(timer);
      timer = setTimeout(() => show(node, "pointer"), warm ? 0 : 300);
    });
    root.addEventListener("pointerout", (e) => { if (e.pointerType !== "touch" && e.target.closest(TARGET)) hide("pointer"); });
    root.addEventListener("pointerdown", () => hide(), true);
    // Touch has no hover: a tap shows the tip until the next tap.
    root.addEventListener("pointerup", (e) => {
      const node = e.pointerType === "touch" && e.target.closest("[data-tooltip]");
      if (node) show(node, "touch");
    });
    root.addEventListener("focusin", (e) => {
      const node = e.target.closest?.("[data-tooltip]");
      if (node && node.matches(":focus-visible")) show(node, "focus");
    });
    root.addEventListener("focusout", (e) => { if (e.target === target) hide("focus"); });
    root.addEventListener("keydown", (e) => { if (e.key === "Escape" && tip?.isConnected) hide(); });
    // A tip whose node is removed or hidden (a drawer closed, a list re-rendered) goes with it.
    if (typeof MutationObserver !== "undefined") {
      new MutationObserver(() => { if (target && gone(target)) hide(); })
        .observe(root, { childList: true, subtree: true, attributes: true, attributeFilter: ["hidden", "inert", "data-state"] });
    }
  }

  const exitRuns = new WeakMap();
  /** Play the exit (opacity, 140ms) then run done(); instant under reduced motion. */
  function exit(node, done) {
    node.setAttribute("data-state", "closing");
    const run = (exitRuns.get(node) ?? 0) + 1;
    exitRuns.set(node, run);
    let ran = false;
    // A reopen clears data-state; a newer exit replaces this one. Either way `done` must not run.
    const finish = () => {
      if (ran) return;
      ran = true;
      if (exitRuns.get(node) === run && node.getAttribute("data-state") === "closing") done();
    };
    node.addEventListener("animationend", finish, { once: true });
    setTimeout(finish, 200);
  }

  /* ── Geometry for the run graph and timeline ── */

  /** One path for a DAG edge from the source's right port (sx, sy) to the target's left port
   *  (tx, ty), bending at x = bx. Merge into one target: pass bx = tx - gap / 2 for every edge;
   *  fan out of one source: bx = sx + gap / 2 (the target rule wins when both apply). */
  function edgePath(sx, sy, tx, ty, bx = sx + (tx - sx) / 2, radius = 4) {
    const dy = ty - sy;
    if (dy === 0) return `M${sx} ${sy} H${tx}`;
    const r = Math.min(radius, Math.abs(dy) / 2, Math.abs(bx - sx), Math.abs(tx - bx));
    const s = dy > 0 ? 1 : -1;
    return `M${sx} ${sy} H${bx - r} Q${bx} ${sy} ${bx} ${sy + s * r} V${ty - s * r} Q${bx} ${ty} ${bx + r} ${ty} H${tx}`;
  }

  /** Value-placed timeline ticks: the smallest "nice" domain ≥ total seconds with 3–5 intervals.
   *  Returns { domain, ticks: [{ at (0..1), label }] }; bars use start / domain and duration / domain. */
  function timelineTicks(totalSeconds) {
    const steps = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200];
    const total = Math.max(1, totalSeconds);
    let step = steps[steps.length - 1];
    for (const s of steps) { const n = Math.ceil(total / s); if (n >= 3 && n <= 5) { step = s; break; } if (n < 3) { step = s; break; } }
    const n = Math.max(1, Math.ceil(total / step));
    const domain = step * n;
    const fmt = (v) => (v === 0 ? "0s" : v % 3600 === 0 ? `${v / 3600}h` : v % 60 === 0 ? `${v / 60}m` : `${v}s`);
    return { domain, ticks: Array.from({ length: n + 1 }, (_, i) => ({ at: (i * step) / domain, label: fmt(i * step) })) };
  }

  window.MCPKit = {
    version: "1.0.0",
    icons: Object.keys(ICONS),
    icon, statusMark, artifactGlyph, brand, el, esc,
    applyTheme, applyHostContext,
    reportSize, httpUrl, openLink, bindLinks, readContext, hasFeature, applyBrand, announce, demoControls,
    morph, reconcile, listbox, rovingTabs, toggle, bindDisclosure, copyText, copyButton, flavorLogo,
    setBusy, tooltips, exit, edgePath, timelineTicks,
  };
})();
