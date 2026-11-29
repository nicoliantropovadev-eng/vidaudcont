// Runs the Apps Script connector against an in-memory fake of the Sheets API.
// usage: node tests/gs_harness.js <connector.gs> <requests.json>   -> prints JSON responses and the final grid
const fs = require("fs");
const vm = require("vm");

const [, , gsPath, reqPath] = process.argv;
const grid = JSON.parse(fs.readFileSync(reqPath, "utf8")).grid;  // array of rows (arrays of strings)
const colors = JSON.parse(fs.readFileSync(reqPath, "utf8")).colors || {};  // "row,col" -> {bg, fg}
const formats = {};

const more = JSON.parse(fs.readFileSync(reqPath, "utf8")).sheets || {};  // other sheets: name -> grid

function makeSheet(name, grid) {
function cell(r, c) { return (grid[r - 1] || [])[c - 1] || ""; }

return {
  getName: () => name,
  getLastRow: () => {
    let n = grid.length;
    while (n > 0 && !(grid[n - 1] || []).some((v) => String(v) !== "")) n--;
    return n;
  },
  getLastColumn: () => Math.max(0, ...grid.map((r) => r.length)),
  getRange: (row, col, nrows, ncols) => ({
    getDisplayValues: () => {
      const out = [];
      for (let r = 0; r < (nrows || 1); r++) {
        const line = [];
        for (let c = 0; c < (ncols || 1); c++) line.push(String(cell(row + r, col + c)));
        out.push(line);
      }
      return out;
    },
    getBackgrounds: () => {
      const out = [];
      for (let r = 0; r < (nrows || 1); r++) {
        const line = [];
        for (let c = 0; c < (ncols || 1); c++) line.push((colors[`${row + r},${col + c}`] || {}).bg || "#ffffff");
        out.push(line);
      }
      return out;
    },
    getFontColors: () => {
      const out = [];
      for (let r = 0; r < (nrows || 1); r++) {
        const line = [];
        for (let c = 0; c < (ncols || 1); c++) line.push((colors[`${row + r},${col + c}`] || {}).fg || "#000000");
        out.push(line);
      }
      return out;
    },
    getValues: () => {
      const out = [];
      for (let r = 0; r < (nrows || 1); r++) {
        const line = [];
        for (let c = 0; c < (ncols || 1); c++) line.push(cell(row + r, col + c));
        out.push(line);
      }
      return out;
    },
    setValues: (vals) => vals.forEach((line, r) => line.forEach((v, c) => {
      while (grid.length < row + r) grid.push([]);
      const g = grid[row + r - 1];
      while (g.length < col + c) g.push("");
      g[col + c - 1] = v;
    })),
    clearContent: () => {
      for (let r = 0; r < (nrows || 1); r++) for (let c = 0; c < (ncols || 1); c++) {
        const g = grid[row + r - 1];
        if (g && g.length >= col + c) g[col + c - 1] = "";
      }
    },
    setNumberFormat: (f) => { formats[`${row},${col}`] = f; },
    setValue: (v) => {
      while (grid.length < row) grid.push([]);
      const line = grid[row - 1];
      while (line.length < col) line.push("");
      line[col - 1] = v;
    },
  }),
};
}
const sheet = makeSheet("Sheet1", grid);
const sheets = [sheet];
const grids = { Sheet1: grid };
Object.keys(more).forEach((n) => { grids[n] = more[n]; sheets.push(makeSheet(n, more[n])); });
const ctx = {
  SpreadsheetApp: {
    getActiveSpreadsheet: () => ({ getName: () => "Test table", getSheets: () => sheets,
                                   getSheetByName: (n) => sheets.find((x) => x.getName() === n) || null,
                                   insertSheet: (n) => { grids[n] = []; const x = makeSheet(n, grids[n]); sheets.push(x); return x; } }),
    flush: () => {},
  },
  LockService: { getScriptLock: () => ({ waitLock: () => {}, releaseLock: () => {} }) },
  ContentService: {
    MimeType: { JSON: "application/json" },
    createTextOutput: (s) => ({ text: s, setMimeType() { return this; } }),
  },
  JSON, String, Number, Math,
};
vm.createContext(ctx);
const src = fs.readFileSync(gsPath, "utf8").replace("__VIDAUDCONT_KEY__", "k123");
vm.runInContext(src, ctx);
const requests = JSON.parse(fs.readFileSync(reqPath, "utf8")).requests;
const responses = requests.map((q) => {
  const res = q.method === "GET" ? ctx.doGet({ parameter: q.body }) : ctx.doPost({ postData: { contents: JSON.stringify(q.body) } });
  return JSON.parse(res.text);
});
console.log(JSON.stringify({ responses, grid, formats, sheets: grids }));
