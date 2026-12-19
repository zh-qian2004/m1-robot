const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../../static/app.js"), "utf8");

function loadDashboardApp({ fetchImpl } = {}) {
  const elements = new Map();
  const element = id => {
    if (!elements.has(id)) {
      const value = {
        id,
        value: "0",
        disabled: true,
        textContent: "",
        hidden: true,
        dataset: {},
        className: "",
        style: {},
        listeners: {},
        children: [],
        classList: { toggle() {}, add() {}, remove() {} },
        addEventListener(name, callback) { this.listeners[name] = callback; },
        querySelector() { return element(`${id}-label`); },
        querySelectorAll() { return []; },
        replaceChildren(...children) { this.children = children; },
        append(...children) { this.children.push(...children); },
        removeAttribute(name) { delete this[name]; },
        checkValidity() { return true; },
        reportValidity() {},
      };
      elements.set(id, value);
    }
    return elements.get(id);
  };
  const requests = [];
  const fetch = fetchImpl || ((url, options) => new Promise(resolve => {
    requests.push({ url, options, resolve });
  }));
  const document = {
    hidden: false,
    getElementById: element,
    querySelector: element,
    querySelectorAll() { return []; },
    createElement: element,
    addEventListener() {},
  };
  const context = vm.createContext({
    __M1_DASHBOARD_TEST_MODE__: true,
    document,
    window: { addEventListener() {}, devicePixelRatio: 1 },
    fetch,
    AbortController,
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    performance: { now: () => 0 },
    console,
    Date,
    URL,
  });
  vm.runInContext(source, context, { filename: "dashboard/static/app.js" });
  return { context, hooks: context.M1DashboardTestHooks, element, elements, requests };
}

module.exports = { loadDashboardApp };
