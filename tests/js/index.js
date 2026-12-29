// `node --test tests/js` 會把這個資料夾當成一個模組載入（也就是這個 index.js）：在這裡載入每個 *.test.js。
// 單獨跑一個檔：node --test tests/js/packer.test.js
"use strict";
const fs = require("fs");
const path = require("path");

for (const f of fs.readdirSync(__dirname).filter((n) => n.endsWith(".test.js")).sort()) {
  require(path.join(__dirname, f));
}
