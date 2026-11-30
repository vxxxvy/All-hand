// Test-only (loaded through NODE_OPTIONS into the Playwright driver of the live-test worker).
// Chromium resolves *.test via --host-resolver-rules; the worker also re-issues third-party sub-requests of a
// session page through Playwright's own HTTP client (route.fetch), which resolves names in this Node process.
// This maps the same RFC 6761 *.test names to 127.0.0.1 here. Every other name resolves normally.
const dns = require("dns");
const isTest = (h) => typeof h === "string" && /\.test\.?$/i.test(h);
const orig = dns.promises.lookup.bind(dns.promises);
dns.promises.lookup = (hostname, options) => {
  if (!isTest(hostname)) return orig(hostname, options);
  const a = {address: "127.0.0.1", family: 4};
  return Promise.resolve(options && options.all ? [a] : a);
};
const origCb = dns.lookup;
dns.lookup = function (hostname, options, cb) {
  if (typeof options === "function") { cb = options; options = {}; }
  if (!isTest(hostname)) return origCb.call(dns, hostname, options, cb);
  const a = {address: "127.0.0.1", family: 4};
  process.nextTick(() => (options && options.all ? cb(null, [a]) : cb(null, a.address, a.family)));
};
