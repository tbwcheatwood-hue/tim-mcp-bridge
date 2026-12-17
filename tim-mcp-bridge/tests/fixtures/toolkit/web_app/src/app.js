export function greeting(name) {
  return `Hello from Tim bridge, ${name}!`;
}

export function mount(root) {
  if (!root) return;
  root.innerHTML = `<h1>${greeting("world")}</h1>`;
}

if (typeof document !== "undefined") {
  mount(document.getElementById("app"));
}
