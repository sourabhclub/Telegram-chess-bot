/* Chess Arena Stockfish 19 Lite single-threaded Web Worker bridge.
 * Uses multiple public CDN mirrors and loads the matching WASM from the same mirror.
 * Upstream: https://github.com/nmrugg/stockfish.js · stockfish@19.0.1 · GPL-3.0
 */
'use strict';

var STOCKFISH_ENGINE_FILE = 'stockfish-19-lite-single.js';
var STOCKFISH_CDN_BASES = [
  'https://unpkg.com/stockfish@19.0.1/bin/',
  'https://fastly.jsdelivr.net/npm/stockfish@19.0.1/bin/',
  'https://gcore.jsdelivr.net/npm/stockfish@19.0.1/bin/',
  'https://cdn.jsdelivr.net/npm/stockfish@19.0.1/bin/'
];

var EngineModule = self.Module || {};
var loadErrors = [];
var engineLoaded = false;

for (var i = 0; i < STOCKFISH_CDN_BASES.length; i++) {
  var base = STOCKFISH_CDN_BASES[i];

  // Stockfish's Emscripten loader asks locateFile() for the companion WASM.
  // Keep JavaScript and WASM on the same mirror to avoid mixed-CDN requests.
  EngineModule.locateFile = (function (engineBase) {
    return function (path) {
      return engineBase + path;
    };
  })(base);
  self.Module = EngineModule;

  try {
    importScripts(base + STOCKFISH_ENGINE_FILE);
    engineLoaded = true;
    self.postMessage('info string Stockfish 19 Lite loaded from ' + base);
    break;
  } catch (err) {
    loadErrors.push(base + ' -> ' + (err && err.message ? err.message : String(err)));
  }
}

if (!engineLoaded) {
  throw new Error(
    'Stockfish 19 Lite could not load from any configured CDN. ' +
    loadErrors.join(' | ')
  );
}
