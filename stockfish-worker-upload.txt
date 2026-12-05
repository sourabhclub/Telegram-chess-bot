/* Chess Arena Stockfish 19 Lite single-threaded Web Worker bridge.
 * The engine is fetched from jsDelivr; the matching WASM is resolved beside it.
 * Upstream package: https://github.com/nmrugg/stockfish.js (GPL-3.0)
 */
'use strict';
var STOCKFISH_BASE = 'https://cdn.jsdelivr.net/npm/stockfish@19.0.1/bin/';
var Module = self.Module || {};
Module.locateFile = function(path) {
  if (/\.wasm(?:$|\?)/i.test(path)) return STOCKFISH_BASE + path;
  return STOCKFISH_BASE + path;
};
self.Module = Module;
importScripts(STOCKFISH_BASE + 'stockfish-19-lite-single.js');
